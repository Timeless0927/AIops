"""Format-1 public codec cases, sourced from official rc2 market-index tests."""
import copy
import json

import pytest

from apps.aiops_k8s_gateway.dsh_plugin_index import DSHPluginRegistryError, parse_index


def document():
    return {"format": 1, "title": {"en": "Market", "zh": "市场"},
            "metadata": {"categories": {"ops": {"title": "运维"}}, "labels": {"reviewed": {"title": "已审核"}},
                         "sortKeys": {"downloads": {"title": "下载量", "order": "desc"}}},
            "plugins": [{"name": "@fixture/plugin", "icon": "icons/plugin.png", "metadata": {
                "category": "ops", "keywords": ["", "中文", "重复", "重复"], "labels": ["reviewed"], "sortKeys": {"downloads": 12}},
                "versions": [{"version": version, "publishTimestamp": 10, "source": {"type": "npm"}, "engines": {"dsh": "^0.2.0 || 1.0 - 2.0"}} for version in ["1.2.3-rc.1", "1.2.3", "1.10.0"]]}]}


def parse(value):
    return parse_index(json.dumps(value).encode(), index_url="https://market.example/dsh/index.json")


def test_public_codec_normalizes_declared_metadata_relative_icon_and_semver_order():
    value = document()
    value["plugins"][0]["unknown"] = "discard"
    parsed = parse(value)
    plugin = parsed["plugins"][0]
    assert plugin["icon"] == "https://market.example/dsh/icons/plugin.png"
    assert [v["version"] for v in plugin["versions"]] == ["1.10.0", "1.2.3", "1.2.3-rc.1"]
    assert plugin["metadata"] == value["plugins"][0]["metadata"]
    assert parsed["metadata"] == value["metadata"]
    assert "unknown" not in plugin


@pytest.mark.parametrize("mutation", [
    lambda d: d.pop("title"),
    lambda d: d.update(title={"EN": "bad", "en": "good"}),
    lambda d: d.update(title=None),
    lambda d: d["plugins"][0].update(metadata={"category": "missing"}),
    lambda d: d["plugins"][0].update(metadata={"labels": ["reviewed", "reviewed"]}),
    lambda d: d["plugins"][0].update(metadata={"keywords": [1]}),
    lambda d: d["plugins"][0].update(metadata={"sortKeys": {"unknown": 3}}),
    lambda d: d["metadata"]["sortKeys"]["downloads"].update(order=[]),
    lambda d: d["plugins"][0].update(metadata={"sortKeys": {"downloads": 10**400}}),
    lambda d: d["plugins"][0]["versions"][0].update(publishTimestamp=1.5),
    lambda d: d["plugins"][0]["versions"][0].update(publishTimestamp=10**11),
    lambda d: d["plugins"][0]["versions"][0].update(publishTimestamp=10**400),
    lambda d: d["plugins"][0]["versions"][0].update(publishTimestamp=True),
    lambda d: d["plugins"][0]["versions"][0].update(version="1.2.3-1١"),
    lambda d: d["plugins"][0]["versions"][0].update(engines={"dsh": "broken"}),
    lambda d: d["plugins"][0]["versions"][0].update(engines={"dsh": ">=9007199254740992.0.0"}),
    lambda d: d["plugins"][0]["versions"][0].update(engines={"dsh": "1.2.3-" + "a"*257}),
    lambda d: d["plugins"][0]["versions"][0].update(engines={"dsh": "workspace:*"}),
    lambda d: d["plugins"][0].update(icon="data:image/gif;base64,R0lG"),
    lambda d: d["plugins"][0].update(icon="data:image/png;base64,abc"),
    lambda d: d["plugins"][0].update(icon="data:image/png;base64,abcd="),
    lambda d: d["plugins"][0].update(icon="http://cdn.example/a.png"),
    lambda d: d["plugins"][0].update(icon="javascript:alert(1)"),
    lambda d: d["plugins"][0].update(repository={"url": "https://github.com/o/r#main"}),
    lambda d: d["plugins"][0]["versions"][0].update(source={"type": "git", "url": "https://github.com/o/r", "commit": "A"*40}),
])
def test_public_codec_rejects_official_key_failures(mutation):
    value = copy.deepcopy(document())
    mutation(value)
    with pytest.raises(DSHPluginRegistryError):
        parse(value)


def test_inline_icon_decoded_limit_and_proto_declarations_are_data():
    value = document()
    value["plugins"][0]["icon"] = "data:image/png;base64," + "A"*43691 + "="
    assert parse(value)["plugins"][0]["icon"] == value["plugins"][0]["icon"]
    value["plugins"][0]["icon"] = "data:image/png;base64," + "A"*43692
    with pytest.raises(DSHPluginRegistryError):
        parse(value)
    value["plugins"][0].pop("icon")
    value["metadata"]["labels"]["__proto__"] = {"title": "普通标签"}
    value["plugins"][0]["metadata"]["labels"] = ["__proto__"]
    assert parse(value)["plugins"][0]["metadata"]["labels"] == ["__proto__"]


@pytest.mark.parametrize("span", ["*", "^1.2.3", "~1.2", "1.2.x", "1.2 - 2.3", ">=1 <2 || >=3.0.0-rc.1", "=1.2.3+build", "<0.0.0-0"])
def test_full_npm_range_forms(span):
    value = document()
    value["plugins"][0]["versions"][0]["engines"] = {"dsh": span, "node": "discard"}
    versions = parse(value)["plugins"][0]["versions"]
    assert next(v for v in versions if v["version"] == "1.2.3-rc.1")["engines"] == {"dsh": span}


@pytest.mark.parametrize("title", ["\ufeff", "\u2028\u00a0\ufeff"])
def test_ecmascript_whitespace_is_not_a_title(title):
    value = document()
    value["title"] = title
    with pytest.raises(DSHPluginRegistryError) as error:
        parse(value)
    assert error.value.code == "invalid_index"


def test_label_reference_requires_non_whitespace_without_changing_keywords():
    value = document()
    value["metadata"]["labels"][" "] = {"title": "Whitespace declaration"}
    value["plugins"][0]["metadata"]["keywords"] = ["", " ", "\ufeff", "repeat", "repeat"]
    assert parse(value)["plugins"][0]["metadata"]["keywords"] == ["", " ", "\ufeff", "repeat", "repeat"]
    value["title"] = "\u0085"  # Python strips this; ECMAScript stringAt preserves it.
    assert parse(value)["title"] == "\u0085"
    value["plugins"][0]["metadata"]["labels"] = [" "]
    with pytest.raises(DSHPluginRegistryError) as error:
        parse(value)
    assert error.value.code == "invalid_index"


@pytest.mark.parametrize("icon", ["https://[", "//["])
def test_malformed_icon_is_an_invalid_index_domain_error(icon):
    value = document()
    value["plugins"][0]["icon"] = icon
    with pytest.raises(DSHPluginRegistryError) as error:
        parse(value)
    assert error.value.code == "invalid_index"


@pytest.mark.parametrize("segment", ["%2e%2e", ".%2E", "%2e."])
def test_encoded_dot_segments_resolve_icons_and_reject_noncanonical_git(segment):
    value = document()
    value["plugins"][0]["icon"] = segment + "/icon.png"
    assert parse(value)["plugins"][0]["icon"] == "https://market.example/icon.png"
    value["plugins"][0]["versions"][0]["source"] = {"type": "git", "url": f"https://github.com/o/{segment}/r", "commit": "a"*40}
    with pytest.raises(DSHPluginRegistryError) as error:
        parse(value)
    assert error.value.code == "invalid_index"


@pytest.mark.parametrize("versions", [
    ["1.0.0-9007199254740992", "1.0.0-9007199254740993"],
    ["1.0.0-9007199254740993", "1.0.0-9007199254740992"],
    ["1.0.0-9007199254740992.z", "1.0.0-9007199254740993.a"],
    ["1.0.0+first", "1.0.0+second"],
])
def test_npm7_equal_precedence_preserves_input_order(versions):
    value = document()
    value["plugins"][0]["versions"] = [{"version": version, "publishTimestamp": 10, "source": {"type": "npm"}} for version in versions]
    assert [v["version"] for v in parse(value)["plugins"][0]["versions"]] == versions


@pytest.mark.parametrize("version", ["9007199254740992.0.0", "0.9007199254740992.0", "0.0.9007199254740992", "1.0.0+" + "a"*257])
def test_npm7_comparison_limits_fail_typed_only_when_sorting_compares(version):
    value = document()
    entries = [{"version": version, "publishTimestamp": 10, "source": {"type": "npm"}}]
    value["plugins"][0]["versions"] = entries
    assert parse(value)["plugins"][0]["versions"][0]["version"] == version
    entries.append({"version": "1.0.0", "publishTimestamp": 10, "source": {"type": "npm"}})
    with pytest.raises(DSHPluginRegistryError) as error:
        parse(value)
    assert error.value.code == "invalid_index"
