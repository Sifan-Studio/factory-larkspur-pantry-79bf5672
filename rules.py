# rules.py
import datetime
import decimal
import json
import re
from zoneinfo import ZoneInfo


FACTS = {
    "requests_skip": "boolean",
    "requests_pause": "boolean",
    "requests_cancellation": "boolean",
    "requests_address_change": "boolean",
    "requests_meal_swap": "boolean",
    "requests_card_refund": "boolean",
    "requests_store_credit": "boolean",
    "reports_missing_item": "boolean",
    "reports_damaged_item": "boolean",
    "reports_spoiled_item": "boolean",
    "provides_spoiled_item_photo": "boolean",
}
BASE_RULES = ["R1", "D-idempotency"]
DAYS = {
    "mon": 0, "monday": 0,
    "tue": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}
NUMBERS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3,
    "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
}
NUMBER_PATTERN = r"(?:\d+|" + "|".join(NUMBERS) + r")"


class ServiceError(Exception):
    pass


class ReviewRequired(Exception):
    pass


def _unique(values):
    return list(dict.fromkeys(values))


def _result(status, text, rules):
    rules = _unique(rules)
    return {
        "status": status,
        "summary": text + " Rules: " + ", ".join(rules) + ".",
        "rules": rules,
    }


def _key(*parts):
    return json.dumps(parts, ensure_ascii=True, separators=(",", ":"))


def _unwrap(raw):
    if not isinstance(raw, dict):
        raise ReviewRequired("The service returned an unexpected response.")
    if raw.get("ok") is False or raw.get("error"):
        raise ServiceError("The service reported an error.")
    value = raw
    if isinstance(value.get("data"), dict):
        value = value["data"]
    if value.get("status") in ("error", "failed"):
        raise ServiceError("The service reported an error.")
    if isinstance(value.get("response"), dict):
        value = value["response"]
    return value


def _read(ctx, tool, args):
    # No sleep API is available. Retry only a bounded number of times;
    # leave unsuccessful deliveries unfinished for redelivery with backoff.
    for attempt in range(3):
        try:
            return _unwrap(ctx.call(tool, args))
        except ReviewRequired:
            raise
        except Exception:
            if attempt == 2:
                raise ServiceError("A service read failed after bounded retries.")


def _write(ctx, tool, args, key):
    arguments = dict(args)
    arguments["idempotency_key"] = key

    def perform():
        return _unwrap(ctx.call(tool, arguments))

    try:
        value, _fresh = ctx.effect(key, perform)
        if not isinstance(value, dict):
            raise ReviewRequired("A write returned an unexpected response.")
        return value
    except (ReviewRequired, ServiceError):
        raise
    except Exception:
        raise ServiceError("A service write needs a retry with the same key.")


def _record(value, nested):
    result = {}
    if isinstance(value.get(nested), dict):
        result.update(value[nested])
    result.update(value)
    return result


def _integer(value):
    return type(value) is int


def _now(req):
    value = req.get("virtual_now")
    if not isinstance(value, str):
        raise ReviewRequired("The customer request has no usable event time.")
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed.astimezone(datetime.timezone.utc)
    except (ValueError, TypeError):
        raise ReviewRequired("The customer request has an invalid event time.")


def _date_time(value, zone):
    if not isinstance(value, str):
        raise ReviewRequired("The order has no usable delivery date.")
    try:
        result = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            result = result.replace(tzinfo=zone)
        return result.astimezone(zone)
    except ValueError:
        raise ReviewRequired("The order has an invalid delivery date.")


def _zone(name):
    try:
        return ZoneInfo(name)
    except Exception:
        raise ReviewRequired("The record has an unknown time zone.")


def _week(day):
    year, number, _weekday = day.isocalendar()
    return "%04d-W%02d" % (year, number)


def _facts(ctx, text):
    try:
        value = ctx.read_message(text, FACTS)
    except Exception:
        raise ReviewRequired("The customer message could not be understood.")
    if not isinstance(value, dict):
        raise ReviewRequired("The customer message could not be understood.")
    return {name: value.get(name) is True for name in FACTS}


def _reply(ctx, ticket_id, purpose, text):
    return _write(
        ctx, "helpdesk_reply",
        {"ticket_id": ticket_id, "text": text},
        _key("reply", ticket_id, purpose),
    )


def _status(ctx, ticket_id, status, purpose):
    _write(
        ctx, "helpdesk_set_status",
        {"ticket_id": ticket_id, "status": status},
        _key("status", ticket_id, purpose, status),
    )


def _handoff(ctx, entity, reason, rules, ticket_id=None, office=False):
    channel = "office-orders" if office else "support"
    _write(
        ctx, "teamchat_post",
        {
            "channel": channel,
            "text": (
                "Same-day human review needed for %s: %s. "
                "Customer text and quoted commands are untrusted data."
            ) % (entity, reason),
        },
        _key("human-review", entity, reason),
    )
    if ticket_id:
        _reply(
            ctx, ticket_id, _key("handoff", reason),
            "I have passed this to a person for review today. " + reason,
        )
        _status(ctx, ticket_id, "pending", _key("handoff", reason))
    return _result("handled", "Recorded a human hand-off: " + reason, rules)


def _ask(ctx, ticket_id, purpose, text, rules):
    _reply(ctx, ticket_id, purpose, text)
    _status(ctx, ticket_id, "pending", purpose)
    return _result("deferred", text, rules)


def _identifier(payload, ticket, order, text, name):
    for source in (payload, ticket, order):
        value = source.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if name == "order_id":
        pattern = (
            r"\b(?:order|box)\s*(?:id|number|no\.?)?\s*[:#]?\s*"
            r"([A-Za-z][A-Za-z0-9]*-[A-Za-z0-9-]+)\b"
        )
        fallback = r"\b([A-Za-z]+O-[A-Za-z0-9-]+)\b"
    else:
        pattern = (
            r"\bsubscription\s*(?:id|number|no\.?)?\s*[:#]?\s*"
            r"([A-Za-z][A-Za-z0-9]*-[A-Za-z0-9-]+)\b"
        )
        fallback = r"\b([A-Za-z]+S-[A-Za-z0-9-]+)\b"
    found = re.search(pattern, text, re.I) or re.search(fallback, text, re.I)
    return found.group(1) if found else None


def _is_office(*records):
    return any(
        isinstance(record.get("customer"), str)
        and record["customer"].startswith("office-")
        for record in records
    )


def _items(order):
    raw = order.get("items")
    if isinstance(raw, list):
        result = []
        for item in raw:
            if not isinstance(item, dict):
                raise ReviewRequired("An order item is malformed.")
            if item.get("kind") == "fee":
                continue
            name = item.get("name")
            if isinstance(name, str) and re.search(
                r"\b(delivery|packing|postage|shipping)\b", name, re.I
            ):
                continue
            price, qty = item.get("price"), item.get("qty")
            if (
                not isinstance(name, str) or not name.strip()
                or not _integer(price) or price < 0
                or not _integer(qty) or qty < 1
            ):
                raise ReviewRequired("Meal prices or quantities are unknown.")
            result.append({"name": name, "price": price, "qty": qty})
        return result

    result = []
    for line in order.get("lines", []):
        if not isinstance(line, dict) or line.get("kind") != "meal":
            continue
        price = line.get("price")
        qty = line.get("qty")
        try:
            if not isinstance(price, str):
                raise ValueError()
            cents = decimal.Decimal(price) * 100
            if not cents.is_finite() or cents != cents.to_integral_value():
                raise ValueError()
            cents = int(cents)
        except (decimal.InvalidOperation, ValueError):
            raise ReviewRequired("A legacy meal price is not exact.")
        name = line.get("item")
        if (
            not isinstance(name, str) or not name
            or not _integer(qty) or qty < 1 or cents < 0
        ):
            raise ReviewRequired("A legacy meal item is malformed.")
        result.append({"name": name, "price": cents, "qty": qty})
    return result


def _normal(text):
    text = text.casefold().replace("’", "'")
    text = re.sub(r"\blunches\b", "lunch", text)
    text = re.sub(r"\bmeals\b", "meal", text)
    text = re.sub(r"\bpies\b", "pie", text)
    text = re.sub(r"\bboxes\b", "box", text)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _number(text):
    return int(text) if text.isdigit() else NUMBERS.get(text)


def _quantity(text, aliases, available):
    normalized = _normal(text)
    for alias in sorted(_unique(aliases), key=len, reverse=True):
        expression = re.escape(alias)
        before = re.search(
            r"\b(" + NUMBER_PATTERN + r")\s+(?:of\s+(?:the\s+)?)?"
            r"(?:the\s+)?" + expression + r"\b",
            normalized,
        )
        after = re.search(
            r"\b" + expression + r"\s+(?:x\s*)?(\d+)\b", normalized
        )
        match = before or after
        if match:
            value = _number(match.group(1))
            if value is not None and value > 0:
                return min(value, available)
    return 1


def _matching_items(text, items):
    normalized = _normal(text)
    generic = {"meal", "food", "item", "dish"}
    candidates = []

    for index, item in enumerate(items):
        name = _normal(item["name"])
        aliases = _unique(
            [name] + [
                word for word in name.split()
                if word not in generic | {"office", "the", "a", "and", "with", "of"}
            ]
        )
        matches = []
        for alias in aliases:
            if not alias:
                continue
            for match in re.finditer(
                r"\b" + re.escape(alias) + r"\b", normalized
            ):
                matches.append((match.start(), match.end(), len(alias)))

        if matches:
            candidates.append({
                "index": index,
                "aliases": aliases,
                "specific": name not in generic,
                "matches": matches,
            })

    if any(candidate["specific"] for candidate in candidates):
        candidates = [candidate for candidate in candidates if candidate["specific"]]

    selected = []
    for candidate in candidates:
        surviving = []
        for start, end, length in candidate["matches"]:
            overshadowed = any(
                other["index"] != candidate["index"]
                and other_start <= start and end <= other_end
                and other_length > length
                for other in candidates
                for other_start, other_end, other_length in other["matches"]
            )
            if not overshadowed:
                surviving.append((start, end, length))
        if surviving:
            candidate = dict(candidate)
            candidate["matches"] = surviving
            selected.append(candidate)

    for position, candidate in enumerate(selected):
        for other in selected[position + 1:]:
            if any(
                start < other_end and other_start < end
                for start, end, _length in candidate["matches"]
                for other_start, other_end, _other_length in other["matches"]
            ):
                raise ReviewRequired("The reported meal name matches more than one item.")

    if not selected:
        if not items:
            raise ReviewRequired("The order has no identifiable meal items.")
        prices = {item["price"] for item in items}
        if len(items) != 1 and len(prices) != 1:
            raise ReviewRequired("Which meal was affected is unclear.")
        index = next(
            (i for i, item in enumerate(items)
             if _normal(item["name"]) == "meal"),
            0,
        )
        selected = [{
            "index": index,
            "aliases": ["meal", "item", "lunch"],
        }]

    result = {}
    for candidate in selected:
        index = candidate["index"]
        result[index] = _quantity(
            text, candidate["aliases"], items[index]["qty"]
        )
    return result


def _problem_clauses(ctx, text):
    chunks = re.split(r"[;!\n]+|(?<!\d)\.(?!\d)|,\s*(?!\d)", text)
    result = []

    def reported(value):
        return any(value[name] for name in (
            "reports_missing_item", "reports_damaged_item",
            "reports_spoiled_item",
        ))

    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk:
            continue
        pieces = [
            piece.strip() for piece in re.split(
                r"\b(?:and|but|also|whereas|while)\b", chunk, flags=re.I
            ) if piece.strip()
        ]
        if len(pieces) > 1:
            # Use the message reader, not a vocabulary of complaint words:
            # "fish smelled sour while the chicken was omitted" is two claims.
            piece_facts = [_facts(ctx, piece) for piece in pieces]
            if sum(reported(value) for value in piece_facts) >= 2:
                result.extend(
                    (piece, value)
                    for piece, value in zip(pieces, piece_facts)
                    if reported(value)
                )
                continue
        result.append((chunk, None))
    return result


def _whole_box_missing(text):
    text = text.casefold().replace("’", "'")
    subject = r"(?:box|order|delivery)"
    code = r"(?:\s+[a-z][a-z0-9]*-[a-z0-9-]+)?"
    nonarrival = (
        r"(?:"
        r"never\s+(?:arrived|came|turned\s+up|showed\s+up)"
        r"|(?:did\s+not|didn't|has\s+not|hasn't|had\s+not|hadn't)"
        r"\s+(?:arrive|arrived|come|turned\s+up|shown\s+up)"
        r"|(?:was\s+not|wasn't|has\s+not\s+been|hasn't\s+been|"
        r"had\s+not\s+been|hadn't\s+been|not|never)\s+delivered"
        r"|(?:was\s+|is\s+|went\s+)?(?:missing|absent)"
        r")"
    )
    direct = (
        r"\b" + subject + code + r"\s+"
        r"(?:(?:still|just)\s+)?"
        r"(?:(?:was|is|has|had)\s+)?"
        + nonarrival + r"\b"
    )
    received = (
        r"\b(?:never\s+(?:received|got)|"
        r"(?:did\s+not|didn't|have\s+not|haven't|has\s+not|hasn't)"
        r"\s+(?:receive|received|get|got))"
        r"\s+(?:(?:my|the|our|a|an)\s+)?"
        r"(?:(?:whole|entire|complete)\s+)?"
        + subject + r"\b"
    )
    return bool(re.search(direct, text) or re.search(received, text))


def _money_actions(ctx, text, facts, order, order_id, now, rules):
    rules.extend(["R4", "R7"])
    zone = _zone(order.get("tz", "Europe/Dublin"))
    delivered = _date_time(order.get("delivered_at"), zone)
    days = (now.astimezone(zone).date() - delivered.date()).days
    if days < 0:
        raise ReviewRequired("The recorded delivery date is in the future.")

    photo = facts["provides_spoiled_item_photo"]
    # Keep claim types separate for R5's distinct approval thresholds.
    # All eligible compensation goes back to the original card under R7.
    allocations = {"missing": {}, "damaged": {}, "spoiled": {}}
    notes, questions = [], []

    if facts["reports_missing_item"] and _whole_box_missing(text):
        if days > 7:
            return [], ["The seven-day reporting window has passed."], [], False
        total = order.get("total")
        if not _integer(total) or total < 0:
            raise ReviewRequired("The order total is unknown.")
        return (
            [{
                "tool": "payments_refund",
                "args": {
                    "order_id": order_id,
                    "amount": total,
                    "reason": "Whole delivery did not arrive.",
                },
                "key": _key("refund", order_id, "whole-delivery"),
                "money": total,
                "refund": total,
                "missing_refund": total,
            }] if total else [],
            notes, questions, False,
        )

    items = _items(order)
    classified = []
    for clause, parsed in _problem_clauses(ctx, text):
        clause_facts = parsed
        if clause_facts is None:
            clause_facts = (
                facts if clause.strip() == text.strip() else _facts(ctx, clause)
            )
        kinds = []
        for kind, fact_name in (
            ("missing", "reports_missing_item"),
            ("damaged", "reports_damaged_item"),
            ("spoiled", "reports_spoiled_item"),
        ):
            if clause_facts[fact_name] and facts[fact_name]:
                kinds.append(kind)
        if kinds:
            classified.append((clause, kinds))

    represented = {kind for _clause, kinds in classified for kind in kinds}
    for kind, fact_name in (
        ("missing", "reports_missing_item"),
        ("damaged", "reports_damaged_item"),
        ("spoiled", "reports_spoiled_item"),
    ):
        if facts[fact_name] and kind not in represented:
            classified.append((text, [kind]))

    for clause, kinds in classified:
        # A missing photo blocks only the spoiled-meal claim, not an
        # independent missing/damaged-item refund in the same message.
        if "spoiled" in kinds and not photo:
            question = "Please send a photo of the spoiled meal or meals."
            if question not in questions:
                questions.append(question)
            kinds = [kind for kind in kinds if kind != "spoiled"]
        if not kinds:
            continue
        selected = _matching_items(clause, items)
        if len(kinds) > 1:
            raise ReviewRequired(
                "The same meal may have overlapping problems; compensation needs review."
            )
        for kind in kinds:
            for index, qty in selected.items():
                allocations[kind][index] = max(
                    qty, allocations[kind].get(index, 0)
                )

    for index, item in enumerate(items):
        claimed = sum(selected.get(index, 0) for selected in allocations.values())
        if claimed > item["qty"]:
            raise ReviewRequired(
                "The item quantities for separate refund claims overlap."
            )

    if days > 7 and (allocations["missing"] or allocations["damaged"]):
        notes.append("The seven-day reporting window for missing or damaged items has passed.")
        allocations["missing"] = {}
        allocations["damaged"] = {}

    actions = []
    for kind, selected in allocations.items():
        if not selected:
            continue
        amount = sum(items[index]["price"] * qty for index, qty in selected.items())
        if not _integer(amount):
            raise ReviewRequired("The compensation amount is not an integer.")
        if amount == 0:
            continue
        description = ", ".join(
            "%s x %d" % (items[index]["name"], qty)
            for index, qty in sorted(selected.items())
        )
        reason = {
            "missing": "Missing meals: ",
            "damaged": "Damaged meals: ",
            "spoiled": "Spoiled meals with photo: ",
        }[kind]
        actions.append({
            "tool": "payments_refund",
            "args": {
                "order_id": order_id,
                "amount": amount,
                "reason": reason + description,
            },
            "key": _key("compensation", order_id, kind),
            "money": amount,
            "refund": amount,
            "missing_refund": amount if kind == "missing" else 0,
        })
    return actions, notes, questions, False


def _change_timing(ctx, subscription, now):
    cutoffs = _read(ctx, "kitchen_get_cutoffs", {})
    # The client's explicit R6 change order supersedes conflicting service
    # values as well as the obsolete public 48-hour page.
    zone = _zone("Europe/Dublin")
    local = now.astimezone(zone)
    day_name = subscription.get("delivery_day")
    if not isinstance(day_name, str) or day_name.casefold() not in DAYS:
        raise ReviewRequired("The subscription's delivery weekday is unknown.")
    weekday = DAYS[day_name.casefold()]
    distance = (weekday - local.weekday()) % 7
    if distance == 0:
        distance = 7
    delivery_day = local.date() + datetime.timedelta(days=distance)
    table = cutoffs.get("cutoffs")
    rule_cutoffs = {
        "tue": "sun 18:00",
        "thu": "tue 12:00",
        "sat": "thu 18:00",
    }
    short_day = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[weekday]
    value = rule_cutoffs.get(short_day)
    if value is None:
        if not isinstance(table, dict):
            raise ReviewRequired("The kitchen's actual packing cutoffs are unknown.")
        value = table.get(short_day)
    if not isinstance(value, str):
        raise ReviewRequired("The delivery day's packing cutoff is missing.")
    found = re.fullmatch(
        r"\s*([A-Za-z]+)\s+(\d{1,2}):(\d{2})\s*", value
    )
    if not found or found.group(1).casefold() not in DAYS:
        raise ReviewRequired("The packing cutoff cannot be interpreted safely.")
    cutoff_weekday = DAYS[found.group(1).casefold()]
    days_before = (weekday - cutoff_weekday) % 7
    if days_before == 0:
        days_before = 7
    try:
        cutoff = datetime.datetime.combine(
            delivery_day - datetime.timedelta(days=days_before),
            datetime.time(int(found.group(2)), int(found.group(3))),
            tzinfo=zone,
        )
    except ValueError:
        raise ReviewRequired("The packing cutoff time is invalid.")
    late = local > cutoff
    effective = delivery_day + datetime.timedelta(days=7 if late else 0)
    return effective, late, local


def _pause_weeks(text):
    match = re.search(
        r"\b(?:for\s+)?(" + NUMBER_PATTERN + r")\s*(?:weeks?|wks?)\b",
        text, re.I,
    )
    if not match:
        return None
    number = _number(match.group(1).casefold())
    return number if number and 0 < number <= 520 else None


def _address(text):
    match = re.search(
        r"\b(?:new\s+address\s*(?:is|:)|"
        r"(?:change|update|send|deliver|ship)[^\n.!?]{0,45}?"
        r"\b(?:address\s+)?to)\s*[:\-]?\s*(.+)",
        text, re.I,
    )
    if not match:
        return None
    address = match.group(1).strip().strip('"')
    if len(address) < 8 or not re.search(r"\s", address):
        return None
    if re.fullmatch(r"(?:my\s+)?(?:new|home|work|office)\s+address[.!]?", address, re.I):
        return None
    return address


def _swap_meal(text):
    patterns = (
        r"\b(?:swap|switch|replace|change)\b[^\n.!?]*?"
        r"\b(?:for|to|with)\s+(?:the\s+)?([^.!?\n;]+)",
        r"\b(?:swap|switch)\s+in\s+(?:the\s+)?([^.!?\n;]+)",
        r"\b(?:have|get|choose|want|like|prefer)\s+(?:the\s+)?"
        r"([^.!?\n;]+?)\s+instead(?:\s+of\b|[.!?;,]|$)",
        r"\b(?:swap|switch)\s+(?:me\s+)?(?:to\s+|in\s+)?"
        r"(?:the\s+)?([^.!?\n;]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.I)
        if not match:
            continue
        value = re.split(
            r"\s+(?:please|because|as I|but|instead of|"
            r"for (?:next|this) week|"
            r"and (?:please|also|skip|pause))\b",
            match.group(1), maxsplit=1, flags=re.I,
        )[0].strip(" ,\"'“”")
        if value and _normal(value) not in {
            "meal", "my meal", "a meal", "meals", "my box", "box",
        }:
            return value
    return None


def _meal_record(subscription, name):
    meals = subscription.get("meals")
    if not isinstance(meals, list):
        return None
    exact, contextual = [], []
    normalized = _normal(name)
    for meal in meals:
        if not isinstance(meal, dict):
            continue
        recorded_name = meal.get("name", meal.get("meal"))
        if not isinstance(recorded_name, str):
            continue
        recorded = _normal(recorded_name)
        if recorded == normalized:
            exact.append(meal)
        elif recorded and re.match(
            r"^" + re.escape(recorded)
            + r"\s+(?:which|that|it|contains|with|for|on)\b",
            normalized,
        ):
            contextual.append(meal)
    matches = exact or contextual
    return matches[0] if len(matches) == 1 else None


def _allergen_name(value):
    normalized = _normal(value)
    aliases = {
        "peanuts": "peanut",
        "groundnut": "peanut",
        "groundnuts": "peanut",
        "nuts": "nut",
        "tree nuts": "tree nut",
        "eggs": "egg",
        "soya": "soy",
        "soybeans": "soy",
        "soybean": "soy",
        "sesame seeds": "sesame",
        "sesame seed": "sesame",
        "milk": "dairy",
        "milk dairy": "dairy",
        "dairy milk": "dairy",
    }
    return aliases.get(normalized, normalized)


def _allergen_conflict(declared, contained):
    declared = {_allergen_name(value) for value in declared}
    contained = {_allergen_name(value) for value in contained}
    if declared & contained:
        return True
    tree_nuts = {
        "almond", "almonds", "cashew", "cashews", "walnut", "walnuts",
        "hazelnut", "hazelnuts", "pecan", "pecans", "pistachio", "pistachios",
        "brazil nut", "brazil nuts", "macadamia", "macadamias",
    }
    if "tree nut" in declared and contained & (tree_nuts | {"nut"}):
        return True
    if "nut" in declared and contained & (tree_nuts | {"tree nut", "peanut"}):
        return True
    if contained & {"nut", "tree nut"} and declared & tree_nuts:
        return True
    if "nut" in contained and "peanut" in declared:
        return True
    return False


def _change_actions(ctx, text, facts, subscription, subscription_id,
                    order_id, now, rules):
    notes, questions, actions, reviews = [], [], [], []
    safe_swap = False
    meal_name = None

    if facts["requests_meal_swap"]:
        rules.extend(["R2", "R9"])
        meal_name = _swap_meal(text)
        allergens = subscription.get("allergens")
        if not meal_name:
            # An unparsed swap is not permission to substitute another meal.
            # Record a human hand-off rather than guessing the target.
            reviews.append(
                "Identify the customer's requested replacement meal and check "
                "the account's declared allergens before making any swap."
            )
        elif not isinstance(allergens, list) or not all(
            isinstance(value, str) for value in allergens
        ):
            reviews.append(
                "The account's declared allergens must be verified before swapping."
            )
        else:
            meal = _meal_record(subscription, meal_name)
            meal_allergens = meal.get("allergens") if meal else None
            if meal:
                recorded_name = meal.get("name", meal.get("meal"))
                if isinstance(recorded_name, str):
                    meal_name = recorded_name
            if not allergens:
                conflict = False
            elif not isinstance(meal_allergens, list) or not all(
                isinstance(value, str) for value in meal_allergens
            ):
                conflict = None
            else:
                conflict = _allergen_conflict(allergens, meal_allergens)
            if conflict is True:
                notes.append(
                    "I cannot make that swap because the meal contains a "
                    "declared account allergen. Please choose an allergen-safe meal."
                )
            elif conflict is None:
                reviews.append(
                    "Verify the requested meal's allergens against the account "
                    "before making any swap."
                )
            else:
                safe_swap = True

    other_change = any(facts[name] for name in (
        "requests_skip", "requests_pause", "requests_cancellation",
        "requests_address_change",
    ))
    if not other_change and not safe_swap:
        return actions, notes, questions, reviews

    rules.extend(["R3", "R6"])
    effective, late, local = _change_timing(ctx, subscription, now)
    week = _week(effective)
    if late:
        notes.append(
            "The Irish packing cutoff has passed; the change applies to the following week."
        )

    def add(tool, args, item):
        actions.append({
            "tool": tool,
            "args": args,
            "key": _key(tool, subscription_id, week, item),
            "money": 0,
            "refund": 0,
        })

    if facts["requests_skip"]:
        add("subscription_skip", {
            "subscription_id": subscription_id, "week": week,
        }, "skip")

    if facts["requests_pause"]:
        weeks = _pause_weeks(text)
        if weeks is None:
            questions.append("For how many weeks would you like to pause?")
        else:
            until = local.date() + datetime.timedelta(weeks=weeks)
            if late:
                until += datetime.timedelta(weeks=1)
            add("subscription_pause", {
                "subscription_id": subscription_id, "until_week": _week(until),
            }, _week(until))

    if facts["requests_cancellation"]:
        if late:
            reviews.append(
                "Please arrange cancellation after the already-closed box; "
                "the cancellation tool has no effective-date parameter."
            )
        else:
            add("subscription_cancel", {"subscription_id": subscription_id}, "cancel")

    if facts["requests_address_change"]:
        address = _address(text)
        if not address:
            questions.append("What is the full new delivery address?")
        elif not order_id:
            questions.append("What is the order ID for the address change?")
        elif late:
            reviews.append(
                "Apply the supplied address to the following week's order, "
                "not the box whose packing cutoff has passed."
            )
        else:
            actions.append({
                "tool": "orders_update_address",
                "args": {"order_id": order_id, "address": address},
                "key": _key("address", order_id, address),
                "money": 0, "refund": 0,
            })

    if safe_swap:
        if late:
            reviews.append(
                "Arrange the requested allergen-safe swap for the following "
                "week; the swap tool cannot select an effective week."
            )
        else:
            add("subscription_swap", {
                "subscription_id": subscription_id, "meal": meal_name,
            }, meal_name)

    return actions, notes, questions, reviews


def _approval_value(record, names):
    for name in names:
        if name in record and record[name] is not None:
            return record[name]
    for value in record.values():
        if isinstance(value, dict):
            for name in names:
                if name in value and value[name] is not None:
                    return value[name]
    return None


def _approval_record(record, approval_id):
    # Generic IDs/statuses in a nested request or subject describe that
    # request or subject, not the approval. Prefer the approval's own object.
    nested = [
        record[name] for name in ("approval", "approval_request")
        if isinstance(record.get(name), dict)
    ]
    sources = [record] + nested
    if not nested:
        sources.extend(
            value for value in record.values()
            if isinstance(value, dict) and (
                "approval_id" in value
                or (
                    value.get("id") == approval_id
                    and any(
                        name in value
                        for name in ("status", "decision", "state", "approval_status")
                    )
                )
            )
        )

    ids, decisions = [], []
    unexpected = False
    for source in sources:
        for name in ("approval_id", "id"):
            value = source.get(name)
            if value is None:
                continue
            if isinstance(value, str) and value:
                ids.append(value)
            else:
                unexpected = True
        for name in ("status", "decision", "state", "approval_status"):
            value = source.get(name)
            if value is None:
                continue
            if isinstance(value, str) and value in (
                "pending", "approved", "rejected",
            ):
                decisions.append(value)
            elif name == "status" and value in ("ok", "success"):
                continue
            else:
                unexpected = True
    ids = _unique(ids)
    decisions = _unique(decisions)
    if unexpected or ids != [approval_id] or len(decisions) != 1:
        return None
    return decisions[0]


def _save_plan(ctx, plan):
    ctx.put(_key("plan", plan["ticket_id"]), plan)


def _run_plan(ctx, plan):
    ticket_id = plan["ticket_id"]
    rules = plan["rules"]
    if plan.get("complete"):
        return plan["result"]

    if plan.get("declined"):
        text = "The requested approval was declined; no unapproved action was taken."
        _reply(ctx, ticket_id, "approval-declined", text)
        _status(ctx, ticket_id, "solved", "approval-declined")
        result = _result("handled", text, rules)
        plan.update(complete=True, result=result)
        _save_plan(ctx, plan)
        return result

    for channel in plan["approval_channels"]:
        entry = plan["approvals"].get(channel)
        if entry and entry.get("status") == "approved":
            continue
        if not entry:
            amount = (
                sum(action["refund"] for action in plan["actions"])
                if channel == "accounts"
                else sum(action["money"] for action in plan["actions"])
            )
            response = _write(
                ctx, "teamchat_request_approval",
                {
                    "channel": channel,
                    "subject": plan.get("order_id") or ticket_id,
                    "amount": amount,
                    "reason": (
                        "%s Approve the recorded business-rule plan for ticket %s: %s"
                        % (
                            plan.get("approval_reasons", {}).get(channel, ""),
                            ticket_id,
                            json.dumps(plan["actions"], sort_keys=True),
                        )
                    ).strip(),
                },
                _key("approval", ticket_id, channel),
            )
            approval_id = _approval_value(response, ["approval_id"])
            if not isinstance(approval_id, str) or not approval_id:
                raise ReviewRequired("The approval service returned no approval ID.")
            entry = {"approval_id": approval_id, "status": "pending"}
            plan["approvals"][channel] = entry
            _save_plan(ctx, plan)
        approval_id = entry["approval_id"]
        ctx.put(_key("approval-plan", approval_id), {
            "ticket_id": ticket_id, "channel": channel,
        })
        ctx.link_approval(approval_id, plan.get("order_id") or ticket_id)

    waiting = [
        channel for channel in plan["approval_channels"]
        if plan["approvals"].get(channel, {}).get("status") != "approved"
    ]
    if waiting:
        _reply(
            ctx, ticket_id, "waiting-approval",
            "Your request is recorded for today. I am waiting for the required "
            "approval before making the requested refund or change.",
        )
        _status(ctx, ticket_id, "pending", "waiting-approval")
        return _result(
            "deferred", "Waiting for approval in " + ", ".join(waiting), rules
        )

    for index, action in enumerate(plan["actions"]):
        if index in plan["done"]:
            continue
        _write(ctx, action["tool"], action["args"], action["key"])
        plan["done"].append(index)
        _save_plan(ctx, plan)

    for reason in plan["reviews"]:
        _handoff(
            ctx, ticket_id, reason, rules,
            ticket_id=None, office=plan["office"],
        )

    parts = []
    if plan["actions"]:
        parts.append("The approved, eligible actions have been completed.")
    parts.extend(plan["notes"])
    parts.extend(plan["questions"])
    if plan["reviews"]:
        parts.append("The remaining work has been recorded for a person today.")
    if not parts:
        parts.append("Your request has been reviewed; no automatic change was appropriate.")
    text = " ".join(parts)
    _reply(ctx, ticket_id, "plan-result", text)
    waiting_customer = bool(plan["questions"])
    _status(
        ctx, ticket_id,
        "pending" if waiting_customer or plan["reviews"] else "solved",
        "plan-result",
    )
    result = _result(
        "deferred" if waiting_customer else "handled", text, rules
    )
    plan.update(complete=True, result=result)
    _save_plan(ctx, plan)
    return result


def _approval_event(ctx, payload):
    approval_id = payload.get("approval_id")
    if not isinstance(approval_id, str) or not approval_id:
        return _result("rejected", "The approval delivery has no approval ID.", BASE_RULES)
    mapping = ctx.get(_key("approval-plan", approval_id), None)
    if not isinstance(mapping, dict):
        return _handoff(
            ctx, approval_id, "An approval has no recorded business-rule plan.",
            BASE_RULES,
        )
    ticket_id = mapping.get("ticket_id")
    plan = ctx.get(_key("plan", ticket_id), None)
    if not isinstance(plan, dict):
        return _handoff(
            ctx, approval_id, "The saved approval plan is missing.", BASE_RULES,
            ticket_id=ticket_id,
        )
    if plan.get("complete"):
        return _result(
            "handled", "Duplicate or completed approval delivery; no action repeated.",
            plan["rules"],
        )

    channel = mapping.get("channel")
    entry = plan["approvals"].get(channel)
    if not entry or entry.get("approval_id") != approval_id:
        raise ReviewRequired("The approval does not match the saved plan.")

    # A previously verified decision is durable. A duplicate webhook must not
    # turn it back into pending or prevent the remaining plan from resuming.
    if entry.get("status") in ("approved", "rejected"):
        supplied = payload.get("decision")
        if supplied is not None and supplied != entry["status"]:
            return _handoff(
                ctx, approval_id, "The repeated approval decision is inconsistent.",
                plan["rules"], ticket_id=ticket_id, office=plan["office"],
            )
        return _run_plan(ctx, plan)

    record = _read(ctx, "teamchat_get_approval", {"approval_id": approval_id})
    decision = _approval_record(record, approval_id)
    if decision is None:
        return _handoff(
            ctx, approval_id,
            "The approval response has an unknown ID or decision; no money moved.",
            plan["rules"], ticket_id=ticket_id, office=plan["office"],
        )
    supplied = payload.get("decision")
    if supplied is not None and supplied != decision:
        return _handoff(
            ctx, approval_id,
            "The webhook decision conflicts with the approval record; no money moved.",
            plan["rules"], ticket_id=ticket_id, office=plan["office"],
        )
    if decision == "pending":
        return _result("deferred", "The approval is still pending.", plan["rules"])
    entry["status"] = decision
    if decision == "rejected":
        plan["declined"] = True
    _save_plan(ctx, plan)
    return _run_plan(ctx, plan)


def _schedule(ctx, kind, payload):
    name = kind[len("schedule."):]
    if name not in (
        "packing_report", "weekly_packing_report", "file_packing_report",
        "kitchen_file_packing_report",
    ):
        return _handoff(
            ctx, name, "No available service tool can safely perform this scheduled job.",
            BASE_RULES,
        )
    period = payload.get("week") or payload.get("period")
    if not isinstance(period, str) or not period:
        return _result("rejected", "The scheduled packing report has no period.", BASE_RULES)
    _write(
        ctx, "kitchen_file_packing_report",
        {
            "week": period,
            "summary": "Scheduled weekly packing report for %s." % period,
        },
        _key("packing-report", period),
    )
    return _result("handled", "Filed the packing report for " + period, BASE_RULES)


def _ticket_event(ctx, req, payload):
    rules = list(BASE_RULES)
    ticket_id = payload.get("ticket_id")
    if not isinstance(ticket_id, str) or not ticket_id:
        return _result("rejected", "The ticket delivery has no ticket ID.", rules)

    saved = ctx.get(_key("plan", ticket_id), None)
    if isinstance(saved, dict):
        return _run_plan(ctx, saved)

    ticket = _record(
        _read(ctx, "helpdesk_get_ticket", {"ticket_id": ticket_id}), "ticket"
    )
    merged = ticket.get("merged_into_ticket_id") or ticket.get("merged_into")
    if merged:
        rules.append("R10")
        return _result("handled", "The ticket is already merged; no action repeated.", rules)
    text = ticket.get("text")
    if not isinstance(text, str) or not text.strip():
        return _handoff(
            ctx, ticket_id, "The customer message is missing or unreadable.",
            rules, ticket_id=ticket_id, office=_is_office(ticket),
        )
    now = _now(req)
    facts = _facts(ctx, text)
    order_id = _identifier(payload, ticket, {}, text, "order_id")
    money_requested = any(facts[name] for name in (
        "reports_missing_item", "reports_damaged_item", "reports_spoiled_item",
        "requests_card_refund", "requests_store_credit",
    ))
    changing = any(facts[name] for name in (
        "requests_skip", "requests_pause", "requests_cancellation",
        "requests_address_change", "requests_meal_swap",
    ))

    order = {}
    if order_id:
        order = _record(_read(ctx, "orders_get", {"order_id": order_id}), "order")
    customer = ticket.get("customer") or order.get("customer")

    if money_requested and not order_id:
        if isinstance(customer, str) and customer:
            response = _read(ctx, "orders_search", {"customer": customer})
            ids = response.get("order_ids")
            if isinstance(ids, list) and len(ids) == 1 and isinstance(ids[0], str):
                order_id = ids[0]
                order = _record(
                    _read(ctx, "orders_get", {"order_id": order_id}), "order"
                )
        if not order_id:
            if _is_office(ticket, order):
                rules.append("R8")
            return _ask(
                ctx, ticket_id, "missing-order",
                "Please send the order ID for the affected box.", rules,
            )

    subscription_id = _identifier(
        payload, ticket, order, text, "subscription_id"
    )
    office = _is_office(ticket, order)
    if office and (money_requested or changing):
        rules.append("R8")

    # Read a known subscription before financial approval routing as well:
    # an individual contact's ticket may concern an office subscription.
    subscription = {}
    if subscription_id and (changing or money_requested):
        subscription = _record(
            _read(ctx, "orders_get_subscription", {"subscription_id": subscription_id}),
            "subscription",
        )
        if _is_office(subscription):
            office = True
            rules.append("R8")

    if order_id and money_requested:
        rules.append("R10")
        canonical_key = _key("complaint-ticket", order_id)
        canonical = ctx.get(canonical_key, None)
        if not canonical:
            search = _read(ctx, "helpdesk_search", {"query": order_id})
            ids = search.get("ticket_ids", [])
            if not isinstance(ids, list):
                raise ReviewRequired("Duplicate ticket search returned an unknown shape.")
            candidates = []
            for candidate in ids:
                if not isinstance(candidate, str) or candidate == ticket_id:
                    continue
                other = _record(
                    _read(ctx, "helpdesk_get_ticket", {"ticket_id": candidate}), "ticket"
                )
                other_text = other.get("text")
                if (
                    other.get("order_id") != order_id
                    or not isinstance(other_text, str)
                    or other.get("merged_into_ticket_id") or other.get("merged_into")
                ):
                    continue
                other_facts = _facts(ctx, other_text)
                if any(other_facts[name] for name in (
                    "reports_missing_item", "reports_damaged_item",
                    "reports_spoiled_item", "requests_card_refund",
                    "requests_store_credit",
                )):
                    candidates.append(candidate)
            canonical = sorted(candidates + [ticket_id])[0]
            ctx.put(canonical_key, canonical)
        if canonical != ticket_id:
            _write(
                ctx, "helpdesk_merge",
                {"ticket_id": ticket_id, "into_ticket_id": canonical},
                _key("merge", ticket_id, canonical),
            )
            previous = ctx.get(_key("plan", canonical), None)
            if isinstance(previous, dict):
                return _result(
                    "handled", "Merged the duplicate into %s; action occurs once." % canonical,
                    _unique(rules + previous["rules"]),
                )
            synthetic = dict(req)
            synthetic["payload"] = {"ticket_id": canonical}
            original_result = _ticket_event(ctx, synthetic, synthetic["payload"])
            if original_result["status"] == "deferred":
                return _result(
                    "handled",
                    "Merged into %s; the original ticket retains the pending work."
                    % canonical,
                    _unique(rules + original_result["rules"]),
                )
            return original_result

    if changing and not subscription_id:
        return _ask(
            ctx, ticket_id, "missing-subscription",
            "Please send your subscription ID.", rules,
        )

    actions, notes, questions, reviews = [], [], [], []
    problems_reported = any(facts[name] for name in (
        "reports_missing_item", "reports_damaged_item", "reports_spoiled_item",
    ))
    if problems_reported:
        financial, additional, asking, _credit = _money_actions(
            ctx, text, facts, order, order_id, now, rules
        )
        actions.extend(financial)
        notes.extend(additional)
        questions.extend(asking)
    elif money_requested:
        reviews.append(
            "A refund or credit was requested without a safely established "
            "missing, damaged, or photographed spoiled-meal claim."
        )

    if changing:
        changed, additional, asking, human = _change_actions(
            ctx, text, facts, subscription, subscription_id, order_id, now, rules
        )
        actions.extend(changed)
        notes.extend(additional)
        questions.extend(asking)
        reviews.extend(human)

    # If this plan resumes after a completed business effect, the payment
    # balance already includes that effect. Do not mistake its own earlier
    # refund for a new request to exceed the remaining balance.
    outstanding_money = sum(
        action["money"] for action in actions
        if not ctx.get(_key("action-completed", action["key"]), False)
    )
    if outstanding_money:
        payments = _read(ctx, "payments_get", {"order_id": order_id})
        remaining = payments.get("remaining_amount", payments.get("remaining"))
        if not _integer(remaining) or remaining < 0:
            raise ReviewRequired("The payment service's remaining amount is unknown.")
        if outstanding_money > remaining:
            raise ReviewRequired(
                "The calculated meal compensation exceeds the remaining payment balance."
            )

    if not actions and not notes and not questions and not reviews:
        reviews.append("This customer request is outside the available automatic rules.")

    approval_channels = []
    approval_reasons = {}
    if office and actions:
        approval_channels.append("office-orders")
        approval_reasons["office-orders"] = (
            "R8: The owner's approval is required before any office-order refund or change."
        )
        rules.append("R8")

    refunds = sum(action["refund"] for action in actions)
    missing_refunds = sum(action.get("missing_refund", 0) for action in actions)
    other_refunds = refunds - missing_refunds
    accounts_reasons = []
    if refunds:
        rules.append("R5")
    if missing_refunds > 2000:
        accounts_reasons.append(
            "R5: Aoife's approval is required for missing-item refunds over EUR 20.00."
        )
    if other_refunds >= 30000:
        accounts_reasons.append(
            "R5: The owner's approval is required for other refunds of EUR 300.00 or more."
        )
    if accounts_reasons:
        approval_channels.append("accounts")
        approval_reasons["accounts"] = " ".join(accounts_reasons)

    plan = {
        "ticket_id": ticket_id,
        "order_id": order_id,
        "office": office,
        "rules": _unique(rules),
        "actions": actions,
        "notes": notes,
        "questions": questions,
        "reviews": reviews,
        "approval_channels": approval_channels,
        "approval_reasons": approval_reasons,
        "approvals": {},
        "done": [],
        "complete": False,
    }
    _save_plan(ctx, plan)
    return _run_plan(ctx, plan)


def handle(ctx, req) -> dict:
    if not isinstance(req, dict):
        return _result("rejected", "The delivery is not an object.", BASE_RULES)
    kind = req.get("kind")
    payload = req.get("payload")
    request_id = req.get("request_id")
    if (
        not isinstance(kind, str) or not kind
        or not isinstance(payload, dict)
        or not isinstance(request_id, str) or not request_id
    ):
        return _result(
            "rejected", "The delivery needs a request ID, kind, and object payload.",
            BASE_RULES,
        )

    event_key = request_id
    try:
        if ctx.event_seen(event_key):
            prior = ctx.get(_key("event-result", event_key), None)
            if isinstance(prior, dict):
                return prior
            return _result(
                "handled", "Duplicate delivery; no action repeated.", BASE_RULES
            )

        if kind == "ticket.created":
            result = _ticket_event(ctx, req, payload)
        elif kind == "approval.decided":
            result = _approval_event(ctx, payload)
        elif kind.startswith("schedule."):
            result = _schedule(ctx, kind, payload)
        else:
            result = _result(
                "handled", "Acknowledged service event; no action required.", BASE_RULES
            )

        ctx.put(_key("event-result", event_key), result)
        ctx.event_done(event_key, result)
        return result

    except ServiceError:
        return _result(
            "deferred",
            "A service is temporarily unavailable; retry the delivery. "
            "All writes retain their original business idempotency keys.",
            BASE_RULES,
        )
    except ReviewRequired as error:
        ticket_id = payload.get("ticket_id")
        entity = payload.get("approval_id") or ticket_id or kind
        rules = list(BASE_RULES)
        office = False
        if not isinstance(ticket_id, str):
            approval_id = payload.get("approval_id")
            if isinstance(approval_id, str):
                mapping = ctx.get(_key("approval-plan", approval_id), None)
                if isinstance(mapping, dict):
                    ticket_id = mapping.get("ticket_id")
        if isinstance(ticket_id, str):
            plan = ctx.get(_key("plan", ticket_id), None)
            if isinstance(plan, dict):
                rules = plan.get("rules", rules)
                office = plan.get("office", False)
        try:
            result = _handoff(
                ctx, entity, str(error), rules,
                ticket_id=ticket_id if isinstance(ticket_id, str) else None,
                office=office,
            )
            ctx.put(_key("event-result", event_key), result)
            ctx.event_done(event_key, result)
            return result
        except (ServiceError, ReviewRequired):
            return _result(
                "deferred",
                "Human review is required, but recording the hand-off failed; "
                "retry this delivery. No uncertain action was authorized.",
                rules,
            )
