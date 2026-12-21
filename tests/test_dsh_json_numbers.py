"""Public registered-schema JSON numbers and preserved named DTO boundaries."""
import pytest

from aiops.contracts.dsh import DshContractError, validate, validate_json_value


@pytest.mark.parametrize("schema,value", [
    ({"type": "integer"}, 1.0),
    ({"type": "number", "enum": [1]}, 1.0),
    ({"type": "number", "const": 1.0}, 1),
    ({"type": "array", "items": {"type": "integer", "enum": [1, 2.0]}}, [1.0, 2]),
    ({"const": {"values": [1.0, True]}}, {"values": [1, True]}),
    ({"type": "array", "uniqueItems": True}, [1, True]),
])
def test_json_numbers_accept_equivalent_finite_values(schema, value):
    assert validate_json_value(schema, value) is value


@pytest.mark.parametrize("schema,value", [
    ({"type": "integer"}, 1.5), ({"type": "integer"}, True),
    ({"type": "number", "enum": [1]}, True), ({"const": True}, 1.0),
    ({"type": "array", "items": {"type": "integer"}}, [1.0, False]),
    ({"type": "array", "uniqueItems": True}, [1, 1.0]),
    ({"type": "integer"}, float("inf")), ({"type": "number"}, float("nan")),
    ({"const": {"values": [1.0]}}, {"values": [True]}),
])
def test_json_numbers_reject_bool_fractional_nonfinite_and_equal_duplicates(schema, value):
    with pytest.raises(DshContractError):
        validate_json_value(schema, value)


def test_named_dto_integer_representation_remains_strict():
    assert validate("DshCursor", {"native_id": "n", "runtime_epoch": "e", "seq": 1})
    for seq in (1.0, True, 1.5):
        with pytest.raises(DshContractError):
            validate("DshCursor", {"native_id": "n", "runtime_epoch": "e", "seq": seq})
