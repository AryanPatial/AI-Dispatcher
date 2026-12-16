import json

import handlers


def test_api_input_checks():
    post = lambda route, body: handlers.api({"routeKey": route, "body": json.dumps(body)}, None)["statusCode"]
    assert post("POST /requests", {"day": 3, "text": "short"}) == 400
    assert post("POST /requests", {"day": "3", "text": "x" * 50}) == 400
    assert post("POST /changes", {"day": 3}) == 400
    assert handlers.api({"routeKey": "POST /requests", "body": "{not json"}, None)["statusCode"] == 400
    assert handlers.api({"routeKey": "DELETE /x"}, None)["statusCode"] == 404


def test_dynamo_number_round_trip():
    from decimal import Decimal
    assert handlers.from_ddb({"a": Decimal("3"), "b": Decimal("2.5")}) == {"a": 3, "b": 2.5}
