"""Order submission, confirmation and live-menu reconciliation."""

from __future__ import annotations

import logging
import time
from collections import Counter, defaultdict

import wxapi

MEAL_TYPES = wxapi.MEAL_TYPES
MEAL_LABELS = wxapi.MEAL_LABELS
MEAL_CODES = {meal_key: meal_code for meal_key, meal_code in MEAL_TYPES}


def _sorted_day_keys(data):
    return sorted(data.keys(), key=lambda x: int(x) if str(x).isdigit() else 999)


def format_orderdata_from_pending_order(data):
    """Build the ``date~type~id~1~'`` payload for setOrder."""
    formatted_items = []
    for key in _sorted_day_keys(data):
        day_info = data[key]
        date_str = day_info.get("date")
        auto_orders = day_info.get("auto_order", {}) or {}
        for meal_key, meal_code in MEAL_TYPES:
            for item in auto_orders.get(meal_key, []) or []:
                if isinstance(item, dict) and item.get("id"):
                    formatted_items.append(
                        f"{date_str}~{meal_code}~{item['id']}~1~'"
                    )
    return ",".join(formatted_items)


def collect_intended_items(data):
    """Flatten a pending order into confirmable items."""
    items = []
    for key in _sorted_day_keys(data):
        day_info = data[key]
        date_str = day_info.get("date")
        auto_orders = day_info.get("auto_order", {}) or {}
        for meal_key, meal_code in MEAL_TYPES:
            for item in auto_orders.get(meal_key, []) or []:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                items.append(
                    {
                        "day": key,
                        "date": date_str,
                        "meal": meal_key,
                        "meal_code": meal_code,
                        "id": item.get("id"),
                        "name": item.get("name"),
                        "price": item.get("price"),
                    }
                )
    return items


def _active_counts(records):
    counts = Counter()
    for record in records:
        if not wxapi.is_active_detail(record):
            continue
        meal_key = wxapi.detail_meal_key(record)
        name = record.get("DISHESNAME")
        date_str = record.get("ORDERDATE")
        if meal_key and name and date_str:
            counts[(date_str, meal_key, name)] += 1
    return counts


def _missing_items(intended, records):
    counts = _active_counts(records)
    missing = []
    for item in intended:
        key = (item["date"], item["meal"], item["name"])
        if counts[key] > 0:
            counts[key] -= 1
        else:
            missing.append(item)
    return missing


def _confirm_with_retry(authinfo, intended, starttime, endtime):
    failed = []
    for attempt in range(2):
        try:
            records = wxapi.get_order_details(authinfo, starttime, endtime)
            failed = _missing_items(intended, records)
        except Exception as exc:
            logging.warning("Order confirmation query failed: %s", exc)
            failed = intended
        if not failed or attempt == 1:
            return failed
        time.sleep(1.0)
    return failed


def _failed_payload(item, reason):
    return {
        "date": item.get("date"),
        "meal": item.get("meal"),
        "meal_label": MEAL_LABELS.get(item.get("meal"), item.get("meal")),
        "name": item.get("name"),
        "reason": reason,
    }


def _failed_payloads(items, reason):
    return [_failed_payload(item, reason) for item in items]


def submit_pending_order(user_data, data):
    """Submit all dishes in a pending order and verify them remotely.

    Returns ``(success, message, failed_items)``.  The WeChat session is
    unbound only after the confirmation query has run.
    """
    intended = collect_intended_items(data)
    if not intended:
        return True, "没有需要提交的菜品。", []

    formatted = format_orderdata_from_pending_order(data)
    starttime, endtime = wxapi.date_range_for([item["date"] for item in intended])

    try:
        with wxapi.wechat_session(user_data) as authinfo:
            response = wxapi.set_order(authinfo, formatted)
            try:
                payload = response.json()
            except ValueError:
                payload = None

            if response.status_code != 200 or not wxapi.response_is_success(payload):
                detail = response.text[:300]
                # The whole submission was rejected, so none of the intended
                # dishes were placed.  Return them as failures instead of an
                # empty list so the notification email can list every dish.
                failed_items = _failed_payloads(intended, "submit_failed")
                return False, f"订餐系统返回错误: HTTP {response.status_code} {detail}", failed_items

            failed = _confirm_with_retry(authinfo, intended, starttime, endtime)
            failed_items = [_failed_payload(item, "not_confirmed") for item in failed]

            if failed_items:
                message = (
                    f"订单已提交，但 {len(failed_items)} 个菜品未在订餐系统中确认成功。"
                )
                return False, message, failed_items

            return True, "订单已提交并在订餐系统中确认成功。", []
    except Exception as exc:
        logging.exception("Order submission failed")
        return False, f"提交订单失败: {exc}", _failed_payloads(intended, "submit_error")


def apply_order_changes(user_data, cancel_items=None, order_items=None):
    """Execute the explicit cancellations and new orders computed by the client.

    The client diffs desired vs. existing state, so the server never re-reads
    the menu and never cancels anything that was not explicitly requested.
    This keeps a sold-out lunch dish from affecting (e.g. cancelling) dinner.
    """
    normalized_cancels = []
    for item in cancel_items or []:
        if not isinstance(item, dict) or not item.get("detail_id"):
            continue
        meal_key = item.get("meal")
        normalized_cancels.append(
            {
                "date": item.get("date"),
                "meal": meal_key,
                "meal_label": MEAL_LABELS.get(meal_key, meal_key),
                "name": item.get("name"),
                "detail_id": item.get("detail_id"),
            }
        )

    normalized_orders = []
    for item in order_items or []:
        if not isinstance(item, dict):
            continue
        date_str = item.get("date")
        meal_key = item.get("meal")
        dish_id = item.get("id")
        name = item.get("name")
        meal_code = MEAL_CODES.get(meal_key)
        if not date_str or meal_code is None or not dish_id or not name:
            continue
        normalized_orders.append(
            {
                "date": date_str,
                "meal": meal_key,
                "meal_code": meal_code,
                "id": str(dish_id),
                "name": name,
            }
        )

    if not normalized_cancels and not normalized_orders:
        return {
            "success": True,
            "message": "没有需要提交的修改。",
            "cancelled": [],
            "ordered": [],
            "failed_items": [],
        }

    cancelled = []
    ordered = []
    failed_items = []
    ordered_ok = []

    try:
        with wxapi.wechat_session(user_data) as authinfo:
            # 1) cancel exactly the detail rows the client asked to remove
            for item in normalized_cancels:
                entry = dict(item)
                try:
                    payload = wxapi.cancel_order_detail(authinfo, item["detail_id"])
                    entry["success"] = wxapi.response_is_success(payload)
                    entry["message"] = (
                        payload.get("message", "") if isinstance(payload, dict) else ""
                    )
                except Exception as exc:
                    entry["success"] = False
                    entry["message"] = str(exc)
                cancelled.append(entry)

            # 2) place new dishes, grouped per date so one bad date does not
            #    block the others
            orders_by_date = defaultdict(list)
            for item in normalized_orders:
                orders_by_date[item["date"]].append(item)

            for date_str, items in orders_by_date.items():
                formatted = ",".join(
                    f"{date_str}~{item['meal_code']}~{item['id']}~1~'"
                    for item in items
                )
                try:
                    response = wxapi.set_order(authinfo, formatted)
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None
                    ok = response.status_code == 200 and wxapi.response_is_success(payload)
                    message = "" if ok else response.text[:300]
                except Exception as exc:
                    ok = False
                    message = str(exc)

                if ok:
                    ordered_ok.extend(items)
                for item in items:
                    ordered.append(
                        {
                            "date": item["date"],
                            "meal": item["meal"],
                            "meal_label": MEAL_LABELS.get(item["meal"], item["meal"]),
                            "name": item["name"],
                            "success": ok,
                            "message": message,
                        }
                    )

            # 3) confirm only the newly placed dishes; never touch the rest
            if ordered_ok:
                intended = [
                    {"date": item["date"], "meal": item["meal"], "name": item["name"]}
                    for item in ordered_ok
                ]
                dates = sorted({item["date"] for item in ordered_ok})
                starttime, endtime = wxapi.date_range_for(dates)
                missing = _confirm_with_retry(authinfo, intended, starttime, endtime)
                failed_items = [_failed_payload(item, "not_confirmed") for item in missing]
    except Exception as exc:
        logging.exception("Failed to apply order changes")
        return {
            "success": False,
            "message": f"修改订单失败: {exc}",
            "cancelled": cancelled,
            "ordered": ordered,
            "failed_items": failed_items,
        }

    cancel_failed = [entry for entry in cancelled if not entry.get("success")]
    order_failed = [entry for entry in ordered if not entry.get("success")]
    success = not failed_items and not cancel_failed and not order_failed

    message = (
        f"已取消 {len(cancelled)} 项，提交 {len(ordered)} 项"
        f"，失败 {len(failed_items) + len(cancel_failed) + len(order_failed)} 项。"
    )
    return {
        "success": success,
        "message": message,
        "cancelled": cancelled,
        "ordered": ordered,
        "failed_items": failed_items,
    }
