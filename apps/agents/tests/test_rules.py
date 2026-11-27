"""Fight or accept, the part in code: records collected from tool results, and each reason
code's requirements and the facts against the store, read from them."""

from pathlib import Path
from typing import Any

from chargeresolve_agents.rules import check, collect, load_requirements, merge

Json = dict[str, Any]
REQUIREMENTS = load_requirements(
    Path(__file__).parents[3] / "config" / "rules" / "requirements.yaml"
)
ORDER, CHARGE = "LO-100123", "ch_LO-100123"


def _dispute(code: str) -> Json:
    return {"reason_code": code, "order_id": ORDER, "charge_id": CHARGE, "opened_on": "2026-11-20"}


def _order(**changes: Any) -> Json:
    return {
        "order_id": ORDER,
        "customer_id": "cu_1",
        "ships_to": "Portland, OR",
        "refunds": [],
        "returns": [],
        **changes,
    }


def _tracking(location: str, status: str = "delivered") -> Json:
    return {
        "tracking_number": "1Z",
        "shipment_id": f"{ORDER}-F1",
        "events": [
            {"event_id": f"{ORDER}-F1:1", "status": "in_transit", "location": "Reno, NV"},
            {"event_id": f"{ORDER}-F1:2", "status": status, "location": location},
        ],
    }


def _charge(others: list[Json], **changes: Any) -> Json:
    return {
        "charge_id": CHARGE,
        "order_id": ORDER,
        "amount": "84.00 USD",
        "charged_on": "2026-11-01",
        "address_check": "pass",
        "cvc_check": "pass",
        "ip_address": "203.0.113.7",
        "other_charges_same_card": others,
        **changes,
    }


def _other(n: int, **changes: Any) -> Json:
    return {
        "charge_id": f"ch_LO-1000{n}",
        "order_id": f"LO-1000{n}",
        "amount": "40.00 USD",
        "charged_on": f"2026-0{n}-01",
        "ip_address": "203.0.113.7",
        "disputed": False,
        **changes,
    }


def _records(*results: tuple[str, Json]) -> dict[str, Json]:
    found: dict[str, Json] = {}
    for tool, result in results:
        collect(tool, result, found)
    return found


def _check(code: str, *results: tuple[str, Json]) -> Json:
    return check(_dispute(code), _records(*results), REQUIREMENTS[code])


def _met(found: Json) -> dict[str, list[str]]:
    return {r["name"]: r["sources"] for r in found["requirements"] if r["met"]}


def test_nested_records_are_kept_under_their_own_ids() -> None:
    refund = {"refund_id": f"{ORDER}-R1", "amount": "84.00 USD", "date": "2026-11-02"}
    found = _records(("get_order", _order(refunds=[refund])), ("get_charge", _charge([_other(1)])))

    assert found[f"refund:{ORDER}-R1"] == {"tool": "get_order", "record": refund}
    assert found["charge:ch_LO-10001"]["record"]["amount"] == "40.00 USD"
    assert found[f"order:{ORDER}"]["record"]["ships_to"] == "Portland, OR"


def test_a_sources_home_tool_wins_whichever_agent_came_first() -> None:
    conversation = {"conversation_id": "cv_1", "order_id": ORDER, "messages": []}
    first = _records(("get_conversation", conversation))
    second = _records(("get_order", _order()))

    merged = merge(first, second)

    assert merged[f"order:{ORDER}"]["tool"] == "get_order"
    assert merge(second, first)[f"order:{ORDER}"]["tool"] == "get_order"


def test_not_received_is_met_by_a_delivery_in_the_orders_city() -> None:
    found = _check(
        "product_not_received", ("get_order", _order()), ("get_tracking", _tracking("Portland, OR"))
    )

    assert _met(found) == {"delivered_in_city": [f"tracking:{ORDER}-F1:2"]}
    assert found["usable"] and found["against"] == []


def test_a_delivery_elsewhere_is_no_evidence_but_a_fact_against() -> None:
    found = _check(
        "product_not_received",
        ("get_order", _order()),
        ("get_tracking", _tracking("Austin, TX")),
        ("get_proof_of_delivery", {"pod_id": f"{ORDER}-F1", "location": "Austin, TX"}),
    )

    assert _met(found) == {} and not found["usable"]
    assert found["against"] == [
        {
            "fact": "delivered in Austin, TX, not the order's city",
            "sources": [f"tracking:{ORDER}-F1:2"],
        }
    ]


def test_tracking_with_no_delivery_is_a_fact_against() -> None:
    found = _check(
        "product_not_received",
        ("get_order", _order()),
        ("get_tracking", _tracking("Reno, NV", status="in_transit")),
    )

    assert not found["usable"]
    assert [f["fact"] for f in found["against"]] == ["the carrier's tracking shows no delivery"]


def test_a_signed_proof_of_delivery_in_the_city_is_met() -> None:
    pod = {"pod_id": f"{ORDER}-F1", "location": "portland,  OR", "signed_by": "J. Rivera"}
    found = _check("product_not_received", ("get_order", _order()), ("get_proof_of_delivery", pod))

    assert _met(found) == {"proof_of_delivery_in_city": [f"pod:{ORDER}-F1"]}


def test_only_a_refund_dated_before_the_dispute_counts() -> None:
    before = {"refund_id": f"{ORDER}-R1", "date": "2026-11-02"}
    after = {"refund_id": f"{ORDER}-R2", "date": "2026-11-21"}
    found = _check("credit_not_processed", ("get_order", _order(refunds=[before, after])))

    assert _met(found) == {"refund_before_dispute": [f"refund:{ORDER}-R1"]}


def test_a_return_never_received_is_met_and_one_received_unrefunded_is_against() -> None:
    open_ = {"return_id": f"{ORDER}-RT1", "status": "label_created", "received_on": None}
    received = {"return_id": f"{ORDER}-RT1", "status": "received", "received_on": "2026-11-10"}

    not_received = _check("credit_not_processed", ("get_order", _order(returns=[open_])))
    got_it = _check("credit_not_processed", ("get_order", _order(returns=[received])))

    assert _met(not_received) == {"return_not_received": [f"return:{ORDER}-RT1"]}
    assert _met(got_it) == {} and not got_it["usable"]
    assert got_it["against"][0]["fact"] == "a return was received and not refunded"


def test_unacceptable_is_met_by_a_delivery_with_no_return() -> None:
    delivered = ("get_tracking", _tracking("Portland, OR"))
    started = {"return_id": f"{ORDER}-RT1", "received_on": None}

    kept = _check("product_unacceptable", ("get_order", _order()), delivered)
    returned = _check("product_unacceptable", ("get_order", _order(returns=[started])), delivered)

    assert _met(kept) == {"delivered_no_return": [f"tracking:{ORDER}-F1:2"]}
    assert _met(returned) == {}


def test_any_customer_message_is_usable_evidence() -> None:
    conversation = {
        "conversation_id": "cv_1",
        "order_id": ORDER,
        "messages": [{"message_id": "cv_1:1", "sender": "customer", "text": "Damaged."}],
    }
    found = _check(
        "product_unacceptable", ("get_order", _order()), ("get_conversation", conversation)
    )

    assert _met(found) == {} and found["messages"] == ["message:cv_1:1"] and found["usable"]


def test_fraud_needs_two_earlier_undisputed_charges_from_the_same_ip() -> None:
    two = _check("fraudulent", ("get_charge", _charge([_other(1), _other(2)])))
    one = _check("fraudulent", ("get_charge", _charge([_other(1), _other(2, disputed=True)])))
    other_ip = _check(
        "fraudulent", ("get_charge", _charge([_other(1), _other(2, ip_address="198.51.100.1")]))
    )

    assert _met(two) == {"same_card_history": ["charge:ch_LO-10001", "charge:ch_LO-10002"]}
    assert _met(one) == {} and _met(other_ip) == {}


def test_failed_card_checks_are_a_fact_against() -> None:
    found = _check("fraudulent", ("get_charge", _charge([], address_check="fail")))

    assert found["against"] == [
        {"fact": "the charge's address check failed", "sources": [f"charge:{CHARGE}"]}
    ]


def test_a_duplicate_is_answered_by_a_charge_for_another_order_of_the_same_amount() -> None:
    other_order = _other(1, amount="84.00 USD")
    same_order = {**_other(2, amount="84.00 USD"), "order_id": ORDER}

    separate = _check("duplicate", ("get_charge", _charge([other_order])))
    twice = _check("duplicate", ("get_charge", _charge([same_order])))

    assert _met(separate) == {"other_order_same_amount": ["charge:ch_LO-10001"]}
    assert _met(twice) == {} and not twice["usable"]
    assert twice["against"][0]["fact"] == "the same order was charged again for the same amount"


def test_records_of_other_orders_dont_count() -> None:
    elsewhere = {**_tracking("Portland, OR"), "shipment_id": "LO-999-F1"}
    elsewhere["events"] = [
        {"event_id": "LO-999-F1:1", "status": "delivered", "location": "Portland, OR"}
    ]

    found = _check("product_not_received", ("get_order", _order()), ("get_tracking", elsewhere))

    assert _met(found) == {}
