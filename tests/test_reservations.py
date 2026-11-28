"""Reservation lifecycle, idempotency and route tests."""

from datetime import timedelta

import pytest

from app.common.clock import utcnow
from app.common.errors import BusinessError
from app.enums import ItemStatus, ReservationStatus, Role
from app.extensions import db
from app.models import IdempotencyRecord, Item, Reservation
from app.reservations.services import (
    arbitrate,
    buyer_cancel,
    buyer_complete,
    create_reservation,
    expire_overdue,
    seller_cancel,
    seller_confirm,
)
from tests.helpers import make_category, make_item, make_user, request_id


def _marketplace():
    seller = make_user("seller", roles=[Role.SELLER.value, Role.BUYER.value])
    buyer = make_user("buyer")
    other = make_user("other")
    category = make_category()
    item = make_item(seller, category)
    return seller, buyer, other, item


def _login(client, account, password="password123"):
    return client.post("/auth/login", data={"account": account, "password": password})


def test_create_reservation_locks_item(app):
    seller, buyer, _, item = _marketplace()

    reservation, replayed = create_reservation(buyer, item.id, request_id())

    assert replayed is False
    assert reservation.status == ReservationStatus.PENDING.value
    assert reservation.expires_at - reservation.created_at == timedelta(hours=48)
    assert db.session.get(Item, item.id).status == ItemStatus.RESERVED.value


def test_create_reservation_requires_buyer_role(app):
    seller, _, _, item = _marketplace()
    admin = make_user("admin2", roles=[Role.ADMIN.value])
    db.session.commit()

    with pytest.raises(BusinessError):
        create_reservation(admin, item.id, request_id())
    assert db.session.get(Item, item.id).status == ItemStatus.PUBLISHED.value


def test_cannot_reserve_own_or_unpublished_item(app):
    seller, buyer, _, item = _marketplace()
    seller_roles = seller.roles
    assert Role.BUYER.value in seller_roles

    with pytest.raises(BusinessError) as own:
        create_reservation(seller, item.id, request_id())
    assert "自己" in own.value.message

    draft = make_item(seller, item.category, status=ItemStatus.DRAFT.value)
    with pytest.raises(BusinessError):
        create_reservation(buyer, draft.id, request_id())


def test_second_buyer_cannot_take_reserved_item(app):
    _, buyer, other, item = _marketplace()
    create_reservation(buyer, item.id, request_id())

    with pytest.raises(BusinessError) as excinfo:
        create_reservation(other, item.id, request_id())
    assert "不可预约" in excinfo.value.message
    assert Reservation.query.count() == 1


def test_duplicate_request_id_is_idempotent(app):
    _, buyer, _, item = _marketplace()

    rid = request_id()
    first, _ = create_reservation(buyer, item.id, rid)
    second, replayed = create_reservation(buyer, item.id, rid)

    assert replayed is True
    assert second.id == first.id
    assert Reservation.query.count() == 1


def test_seller_confirm_moves_item_to_confirmed(app):
    seller, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())

    seller_confirm(seller, reservation.id)

    assert reservation.status == ReservationStatus.CONFIRMED.value
    assert reservation.seller_handled_at is not None
    assert db.session.get(Item, item.id).status == ItemStatus.CONFIRMED.value


def test_concurrent_reservation_conflict_is_reported(app):
    seller, buyer, other, item = _marketplace()
    # Simulate another buyer winning the race: an active row exists while the
    # item row still reads as published for the request being served.
    db.session.add(
        Reservation(
            item_id=item.id,
            buyer_id=other.id,
            request_id="race-first",
            status=ReservationStatus.PENDING.value,
            expires_at=utcnow() + timedelta(hours=48),
        )
    )
    db.session.commit()

    with pytest.raises(BusinessError) as excinfo:
        create_reservation(buyer, item.id, request_id())
    assert "其他买家" in excinfo.value.message


def test_request_id_expires_after_24_hours(app):
    _, buyer, _, item = _marketplace()
    rid = request_id()
    first, _ = create_reservation(buyer, item.id, rid)
    buyer_cancel(buyer, first.id)

    record = IdempotencyRecord.query.one()
    record.created_at = utcnow() - timedelta(hours=25)
    db.session.commit()

    with pytest.raises(BusinessError) as excinfo:
        create_reservation(buyer, item.id, rid)
    assert "过期" in excinfo.value.message

    second, replayed = create_reservation(buyer, item.id, request_id())
    assert replayed is False
    assert second.id != first.id


def test_invalid_request_id_is_rejected(app):
    _, buyer, _, item = _marketplace()

    with pytest.raises(BusinessError) as not_uuid:
        create_reservation(buyer, item.id, "not-a-uuid")
    assert "格式" in not_uuid.value.message

    with pytest.raises(BusinessError):
        create_reservation(buyer, item.id, "11111111-1111-1111-8111-111111111111")


def test_cannot_cancel_after_confirmation(app):
    seller, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())
    seller_confirm(seller, reservation.id)

    with pytest.raises(BusinessError) as buyer_error:
        buyer_cancel(buyer, reservation.id)
    assert "仲裁" in str(buyer_error.value)

    with pytest.raises(BusinessError) as seller_error:
        seller_cancel(seller, reservation.id)
    assert "仲裁" in str(seller_error.value)


def test_only_item_seller_can_confirm(app):
    seller, buyer, other, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())

    with pytest.raises(BusinessError) as excinfo:
        seller_confirm(other, reservation.id)
    assert excinfo.value.status_code == 403


def test_seller_cancel_puts_item_back_on_sale(app):
    seller, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())

    seller_cancel(seller, reservation.id, "商品已卖出")

    assert reservation.status == ReservationStatus.CANCELLED.value
    assert reservation.cancel_reason == "商品已卖出"
    assert db.session.get(Item, item.id).status == ItemStatus.PUBLISHED.value


def test_buyer_cancel_puts_item_back_on_sale(app):
    _, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())

    buyer_cancel(buyer, reservation.id, "不想要了")

    assert reservation.status == ReservationStatus.CANCELLED.value
    assert db.session.get(Item, item.id).status == ItemStatus.PUBLISHED.value


def test_buyer_complete_requires_confirmation(app):
    seller, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())

    with pytest.raises(BusinessError):
        buyer_complete(buyer, reservation.id)

    seller_confirm(seller, reservation.id)
    buyer_complete(buyer, reservation.id)

    assert reservation.status == ReservationStatus.COMPLETED.value
    assert reservation.completed_at is not None
    assert db.session.get(Item, item.id).status == ItemStatus.COMPLETED.value


def test_buyer_cannot_complete_when_item_taken_down(app):
    seller, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())
    seller_confirm(seller, reservation.id)

    item.status = ItemStatus.OFF_SHELF.value
    db.session.commit()

    with pytest.raises(BusinessError) as excinfo:
        buyer_complete(buyer, reservation.id)
    assert "仲裁" in str(excinfo.value)


def test_pending_reservation_expires_after_48_hours(app):
    _, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())

    reservation.expires_at = utcnow() - timedelta(minutes=1)
    db.session.commit()

    assert expire_overdue() == 1
    assert reservation.status == ReservationStatus.EXPIRED.value
    assert db.session.get(Item, item.id).status == ItemStatus.PUBLISHED.value


def test_confirm_after_deadline_expires_instead(app):
    seller, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())
    reservation.expires_at = utcnow() - timedelta(hours=1)
    db.session.commit()

    with pytest.raises(BusinessError) as excinfo:
        seller_confirm(seller, reservation.id)
    assert "失效" in str(excinfo.value)
    assert db.session.get(Item, item.id).status == ItemStatus.PUBLISHED.value


def test_admin_arbitration(app):
    seller, buyer, _, item = _marketplace()
    admin = make_user("admin", roles=[Role.ADMIN.value])
    db.session.commit()
    reservation, _ = create_reservation(buyer, item.id, request_id())
    seller_confirm(seller, reservation.id)

    arbitrate(admin, reservation.id, "completed", "双方确认已交付")

    assert reservation.status == ReservationStatus.COMPLETED.value
    assert db.session.get(Item, item.id).status == ItemStatus.COMPLETED.value


def test_non_admin_cannot_arbitrate(app):
    seller, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())
    seller_confirm(seller, reservation.id)

    with pytest.raises(BusinessError) as excinfo:
        arbitrate(buyer, reservation.id, "cancelled")
    assert excinfo.value.status_code == 403


def test_reserve_route_creates_one_reservation(client, app):
    _, buyer, _, item = _marketplace()

    _login(client, "buyer")
    response = client.post(
        f"/reservations/item/{item.id}", data={"request_id": request_id()}
    )
    assert response.status_code == 302

    reservation = Reservation.query.one()
    assert reservation.buyer_id == buyer.id
    assert db.session.get(Item, item.id).status == ItemStatus.RESERVED.value


def test_reserve_route_deduplicates_double_submit(client, app):
    _, _, _, item = _marketplace()
    _login(client, "buyer")
    rid = request_id()

    for _ in range(2):
        client.post(f"/reservations/item/{item.id}", data={"request_id": rid})

    assert Reservation.query.count() == 1


def test_reservation_pages_render(client, app):
    seller, buyer, _, item = _marketplace()
    admin = make_user("admin", roles=[Role.ADMIN.value])
    db.session.commit()
    reservation, _ = create_reservation(buyer, item.id, request_id())
    seller_confirm(seller, reservation.id)

    _login(client, "buyer")
    assert client.get("/reservations/").status_code == 200
    assert client.get(f"/reservations/{reservation.id}").status_code == 200
    assert client.get("/seller/reservations/").status_code == 403

    client.get("/auth/logout")
    _login(client, "seller")
    assert client.get("/seller/reservations/").status_code == 200

    client.get("/auth/logout")
    _login(client, "admin")
    assert client.get("/admin/reservations/").status_code == 200


def test_seller_page_lists_pending_reservation(client, app):
    seller, buyer, _, item = _marketplace()
    create_reservation(buyer, item.id, request_id())

    _login(client, "seller")
    body = client.get("/seller/reservations/").get_data(as_text=True)

    assert item.name in body
    assert buyer.nickname in body
    assert "确认预约" in body


def test_confirm_route_moves_state(client, app):
    seller, buyer, _, item = _marketplace()
    reservation, _ = create_reservation(buyer, item.id, request_id())

    _login(client, "seller")
    client.post(f"/seller/reservations/{reservation.id}/confirm")

    assert reservation.status == ReservationStatus.CONFIRMED.value


def test_contact_visible_only_after_confirmation(client, app):
    seller, buyer, _, item = _marketplace()
    item.contact = "微信：confirmed-only"
    db.session.commit()
    _login(client, "buyer")
    body = client.get(f"/market/{item.id}").get_data(as_text=True)
    assert "确认预约后可见" in body
    assert "confirmed-only" not in body

    reservation, _ = create_reservation(buyer, item.id, request_id())
    seller_confirm(seller, reservation.id)
    body = client.get(f"/market/{item.id}").get_data(as_text=True)
    assert item.contact in body
