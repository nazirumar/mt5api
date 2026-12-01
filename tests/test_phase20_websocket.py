"""Phase 20 opt-in WebSocket reliability events."""

from __future__ import annotations

from fastapi.testclient import TestClient

URL = "/ws/market?api_key=test-api-key"


def test_subscription_manager_reliability_opt_in():
    from app.services.subscription_manager import SubscriptionManager

    manager = SubscriptionManager()
    a = manager.connect()
    b = manager.connect()
    manager.authenticate(a)
    manager.authenticate(b)
    assert manager.has_reliability_subscribers() is False

    assert manager.subscribe_reliability(a) is True
    assert manager.has_reliability_subscribers() is True
    manager.publish_reliability({"type": "reliability_event", "data": {"event_type": "quote_stale"}})
    assert manager.queue_for(a).qsize() == 1
    assert manager.queue_for(b).qsize() == 0

    assert manager.unsubscribe_reliability(a) is True
    assert manager.has_reliability_subscribers() is False
    manager.publish_reliability({"type": "reliability_event", "data": {"event_type": "quote_stale"}})
    assert manager.queue_for(a).qsize() == 1


def test_websocket_reliability_actions(app):
    with TestClient(app) as client:
        with client.websocket_connect(URL) as ws:
            assert ws.receive_json()["type"] == "welcome"
            ws.send_json({"action": "subscribe_reliability"})
            subscribed = ws.receive_json()
            assert subscribed["type"] == "reliability_subscribed"
            assert subscribed["data"]["enabled"] is True
            assert app.state.context.subscriptions.has_reliability_subscribers() is True
            app.state.context.subscriptions.publish_reliability(
                {"type": "reliability_event", "data": {"event_type": "quote_stale", "severity": "MEDIUM"}}
            )
            event = ws.receive_json()
            assert event["type"] == "reliability_event"
            assert event["data"]["event_type"] == "quote_stale"
            ws.send_json({"action": "unsubscribe_reliability"})
            unsubscribed = ws.receive_json()
            assert unsubscribed["type"] == "reliability_unsubscribed"
            assert app.state.context.subscriptions.has_reliability_subscribers() is False


def test_websocket_reliability_requires_auth(app):
    with TestClient(app) as client:
        with client.websocket_connect("/ws/market") as ws:
            assert ws.receive_json()["type"] == "auth_required"
            ws.send_json({"action": "subscribe_reliability"})
            error = ws.receive_json()
            assert error["type"] == "error"
            assert error["error"]["code"] == "UNAUTHORIZED"
            assert app.state.context.subscriptions.has_reliability_subscribers() is False


def test_reliability_does_not_flood_unsubscribed_clients(app):
    with TestClient(app) as client:
        with client.websocket_connect(URL) as ws:
            assert ws.receive_json()["type"] == "welcome"
            ws.send_json({"action": "subscribe", "symbols": ["EURUSDm"]})
            assert ws.receive_json()["type"] == "subscribed"
            app.state.context.subscriptions.publish_reliability(
                {"type": "reliability_event", "data": {"event_type": "quote_stale"}}
            )
            # A quote subscription alone must not receive reliability frames.
            app.state.context.subscriptions.publish(
                "EURUSDm", {"type": "quote", "data": {"symbol": "EURUSDm"}}
            )
            assert ws.receive_json()["type"] == "quote"


def test_slow_consumer_backpressure_still_applies(app):
    from app.services.subscription_manager import SubscriptionManager

    manager = SubscriptionManager(max_queue=2)
    client_id = manager.connect()
    manager.authenticate(client_id)
    manager.subscribe_reliability(client_id)
    for index in range(10):
        manager.publish_reliability({"type": "reliability_event", "data": {"index": index}})
    queue = manager.queue_for(client_id)
    assert queue.qsize() == 2
