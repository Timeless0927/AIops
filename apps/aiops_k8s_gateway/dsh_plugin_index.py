"""Pure format-1 index codec, aligned with dsh 0.2.1-rc.2."""

from __future__ import annotations

import base64
import json
import re
from functools import cmp_to_key
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import nodesemver

JSON = dict[str, object]
_LANGUAGE = re.compile(r"[a-z]{2,8}(?:-[a-z0-9]{1,8})*")
_PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*")
_EXACT = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*)?(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?", re.ASCII)
_ICON = re.compile(r"data:image/(svg\+xml|png|jpeg|webp);base64,((?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?)")
_ECMASCRIPT_WHITESPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"


class DSHPluginRegistryError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _fail(path: str, reason: str) -> None:
    raise DSHPluginRegistryError("invalid_index", f"{path}: {reason}")


def _object(value: object, path: str) -> JSON:
    if not isinstance(value, dict):
        _fail(path, "必须是对象")
    return value


def _string(value: object, path: str) -> str:
    if not isinstance(value, str) or not value.strip(_ECMASCRIPT_WHITESPACE):
        _fail(path, "必须是非空白字符串")
    return value


def _localized(value: object, path: str) -> str | dict[str, str]:
    if isinstance(value, str):
        text = _string(value, path)
        if len(text) > 2000:
            _fail(path, "本地化文本超过2000字符")
        return text
    value = _object(value, path)
    if len(value) > 16 or "en" not in value or any(not _LANGUAGE.fullmatch(key) for key in value):
        _fail(path, "必须包含 en，且使用小写语言标识")
    return {key: _string(text, f"{path}.{key}") for key, text in value.items()}


def is_exact_version(value: str) -> bool:
    return _EXACT.fullmatch(value) is not None


def sort_versions(versions: list[JSON], *, field: str = "version") -> list[JSON]:
    def compared_version(value: object) -> nodesemver.SemVer:
        # npm 7 checks these only when the sort actually invokes a comparator.
        if not isinstance(value, str) or len(value) > 256:
            raise ValueError("SemVer comparison length")
        parsed = nodesemver.make_semver(value, False)
        if max(parsed.major, parsed.minor, parsed.patch) > 2**53 - 1:
            raise ValueError("SemVer comparison safe integer")
        return parsed

    def compare(left: JSON, right: JSON) -> int:
        a, b = compared_version(left[field]), compared_version(right[field])
        main = a.compare_main(b)
        if main:
            return main
        if not a.prerelease or not b.prerelease:
            return bool(b.prerelease) - bool(a.prerelease)
        for position in range(max(len(a.prerelease), len(b.prerelease))):
            if position >= len(a.prerelease):
                return -1
            if position >= len(b.prerelease):
                return 1
            x, y = a.prerelease[position], b.prerelease[position]
            if x == y:
                continue
            if isinstance(x, int) and isinstance(y, int):
                # npm compares unequal numeric identifiers as JS Numbers and
                # returns immediately even when rounding makes them equal.
                x, y = float(x), float(y)
            elif isinstance(x, int) != isinstance(y, int):
                return -1 if isinstance(x, int) else 1
            return (x > y) - (x < y)
        return 0

    try:
        return sorted(versions, key=cmp_to_key(lambda a, b: compare(b, a)))
    except (ValueError, TypeError, OverflowError) as exc:
        raise DSHPluginRegistryError("invalid_index", "versions: 无法按 npm SemVer 比较版本") from exc


def _decoded_dot_segments(path: str) -> str:
    # WHATWG recognizes encoded dots only for a whole single/double dot segment.
    segments = []
    for segment in path.split("/"):
        dots = re.sub("%2e", ".", segment, flags=re.IGNORECASE)
        segments.append(dots if dots in (".", "..") else segment)
    return "/".join(segments)


def _url(value: object, path: str, *, https: bool = False, page: bool = False) -> str:
    text = _string(value, path).strip(_ECMASCRIPT_WHITESPACE)
    try:
        parts = urlsplit(text)
        if parts.scheme not in ({"https"} if https else {"https", "http"}) or not parts.hostname or parts.username is not None or parts.password is not None:
            raise ValueError
        port = parts.port
        host = parts.hostname.encode("idna").decode().lower()
        if ":" in host:
            host = f"[{host}]"
        if port is not None and port != (443 if parts.scheme == "https" else 80):
            host += f":{port}"
        if not page and ("?" in text or "#" in text):
            raise ValueError
        pathname = quote(urlsplit(urljoin(f"{parts.scheme}://{host}/", _decoded_dot_segments(parts.path or "/"))).path, safe="/%:@!$&'()*+,;=-._~")
        return urlunsplit((parts.scheme.lower(), host, pathname, parts.query, parts.fragment))
    except (ValueError, UnicodeError):
        _fail(path, "必须是不带凭据的规范 HTTP(S) URL")


def normalize_source_url(value: object) -> str:
    if not isinstance(value, str):
        raise DSHPluginRegistryError("invalid_source_url", "插件索引 URL 必须是字符串")
    text = value.strip().rstrip("/")
    try:
        _url(text, "索引 URL", https=True)
    except DSHPluginRegistryError as exc:
        raise DSHPluginRegistryError("invalid_source_url", "企业插件索引只允许不带凭据的 HTTPS URL") from exc
    return text


def _package_path(value: object, path: str) -> str:
    text = _string(value, path)
    if any(part in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._@+-]+", part) for part in text.split("/")):
        _fail(path, "Git path / repository directory 必须是相对 POSIX 路径")
    return text


def _source(value: object, path: str) -> JSON:
    value = _object(value, path)
    if value.get("type") == "npm":
        return {"type": "npm", **({"registry": _url(value["registry"], path + ".registry", https=True)} if "registry" in value else {})}
    if value.get("type") != "git":
        _fail(path, "source 类型不受支持")
    url = _url(value.get("url"), path + ".url", https=True)
    if url != value["url"] or not re.fullmatch(r"(?:/[^/]+){2,}", urlsplit(url).path) or re.search(r"\.(tgz|tar\.gz)$", urlsplit(url).path, re.IGNORECASE):
        _fail(path, "Git source 必须是规范仓库 URL")
    commit = value.get("commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        _fail(path, "Git source 必须固定小写40位 commit")
    return {"type": "git", "url": url, "commit": commit, **({"path": _package_path(value["path"], path + ".path")} if "path" in value else {})}


def _declarations(value: object, path: str, *, sorting: bool = False) -> JSON:
    result = {}
    for key, entry in _object(value, path).items():
        if not key:
            _fail(path, "声明 id 不能为空")
        entry = _object(entry, f"{path}.{key}")
        result[key] = {"title": _localized(entry.get("title"), f"{path}.{key}.title")}
        if sorting:
            if entry.get("order") not in ("asc", "desc"):
                _fail(path, "order 必须为 asc 或 desc")
            result[key]["order"] = entry["order"]
    return result


def _index_metadata(value: object) -> JSON:
    value = _object(value, "$.metadata")
    return {key: _declarations(value.get(key, {}), f"$.metadata.{key}", sorting=key == "sortKeys") for key in ("categories", "labels", "sortKeys")}


def _plugin_metadata(value: object, index: JSON, path: str) -> JSON:
    value = _object(value, path)
    result = {"keywords": value.get("keywords", []), "labels": value.get("labels", []), "sortKeys": value.get("sortKeys", {})}
    for group in ("keywords", "labels"):
        if not isinstance(result[group], list) or any(not isinstance(item, str) for item in result[group]):
            _fail(path + "." + group, "必须是字符串数组")
    for label in result["labels"]:
        _string(label, path + ".labels")
    if len(set(result["labels"])) != len(result["labels"]) or any(key not in index["labels"] for key in result["labels"]):
        _fail(path, "labels 重复或引用未声明 id")
    if "category" in value:
        category = _string(value["category"], path + ".category")
        if category not in index["categories"]:
            _fail(path, "category 引用未声明 id")
        result["category"] = category
    for key, number in _object(result["sortKeys"], path + ".sortKeys").items():
        if key not in index["sortKeys"] or type(number) not in (int, float) or not -1.7976931348623157e308 <= number <= 1.7976931348623157e308:
            _fail(path, "sortKeys 必须引用声明且为有限数值")
    if len(json.dumps(result, ensure_ascii=False)) > 100_000:
        _fail(path, "metadata 超过平台限制")
    return result


def _icon(value: object, path: str, index_url: str | None) -> str:
    text = _string(value, path)
    if text.startswith("data:"):
        match = _ICON.fullmatch(text)
        try:
            if not match:
                raise ValueError
            payload = base64.b64decode(match[2], validate=True)
            if not payload or len(payload) > 32768:
                raise ValueError
        except ValueError:
            _fail(path, "icon 必须为合法 base64 SVG/PNG/JPEG/WebP，且解码后不超过32 KiB")
        return text
    try:
        parts = urlsplit(text)
        if not parts.scheme and index_url is None:
            _fail(path, "相对 icon 需要真实 index URL")
        reference = urlunsplit(parts._replace(path=_decoded_dot_segments(parts.path)))
        resolved = urljoin(index_url or "", reference)
    except ValueError:
        _fail(path, "icon 必须是合法 URL 引用")
    return _url(resolved, path, https=True, page=True)


def _valid_range(span: str) -> bool:
    # node-semver's Python port lacks npm 7's safe-integer/version-length guard.
    try:
        parsed = nodesemver.Range(span, False)
        return all(not isinstance(item.semver, nodesemver.SemVer) or (
            len(item.semver.version) <= 256 and
            max(item.semver.major, item.semver.minor, item.semver.patch) <= 2**53 - 1
        ) for group in parsed.set for item in group)
    except (ValueError, TypeError, OverflowError):
        return False


def _version(value: object, path: str) -> JSON:
    value = _object(value, path)
    version = _string(value.get("version"), path + ".version")
    if not is_exact_version(version):
        _fail(path, "必须是 exact SemVer")
    timestamp = value.get("publishTimestamp")
    if type(timestamp) not in (int, float) or not 0 <= timestamp < 10**11 or timestamp != int(timestamp):
        _fail(path, "发布时间必须是[0,10^11)内的整数")
    engines = _object(value.get("engines", {}), path + ".engines")
    normalized = {}
    if "dsh" in engines:
        span = _string(engines["dsh"], path + ".engines.dsh")
        if span.startswith("workspace:") or not _valid_range(span):
            _fail(path, "engines.dsh 必须是 npm SemVer range")
        normalized["dsh"] = span
    return {"version": version, "publishTimestamp": float(timestamp), "source": _source(value.get("source"), path + ".source"), "engines": normalized}


def parse_index(raw: bytes, *, index_url: str | None = None) -> JSON:
    if not isinstance(raw, bytes) or len(raw) > 8 * 1024 * 1024:
        raise DSHPluginRegistryError("index_too_large", "插件索引超过 8 MiB 限制")
    try:
        value = json.loads(raw.decode("utf-8"), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (UnicodeError, ValueError) as exc:
        raise DSHPluginRegistryError("invalid_index", "插件索引不是有效 UTF-8 JSON") from exc
    value = _object(value, "$")
    if type(value.get("format")) is not int or value["format"] != 1 or not isinstance(value.get("plugins"), list):
        _fail("$", "插件索引必须使用 format=1 且包含 plugins")
    metadata = _index_metadata(value.get("metadata", {}))
    result = {"title": _localized(value.get("title"), "$.title"), "description": _localized(value["description"], "$.description") if "description" in value else None, "metadata": metadata, "plugins": []}
    names = set()
    for position, plugin in enumerate(value["plugins"]):
        path = f"$.plugins[{position}]"
        plugin = _object(plugin, path)
        name = _string(plugin.get("name"), path + ".name")
        if len(name) > 214 or not _PACKAGE.fullmatch(name) or name in names:
            _fail(path, "插件名称无效或重复")
        names.add(name)
        versions = plugin.get("versions")
        if not isinstance(versions, list) or not versions:
            _fail(path, "缺少版本")
        versions = [_version(entry, path + ".versions") for entry in versions]
        if len({entry["version"] for entry in versions}) != len(versions):
            _fail(path, "版本重复")
        entry = {"name": name, "metadata": _plugin_metadata(plugin.get("metadata", {}), metadata, path + ".metadata"), "versions": sort_versions(versions)}
        for key in ("title", "description"):
            if key in plugin:
                entry[key] = _localized(plugin[key], path + "." + key)
        if "author" in plugin:
            entry["author"] = _string(plugin["author"], path + ".author")
            if len(entry["author"]) > 500:
                _fail(path, "author 超过500字符")
        if "homepage" in plugin:
            entry["homepage"] = _url(plugin["homepage"], path + ".homepage", page=True)
        if "icon" in plugin:
            entry["icon"] = _icon(plugin["icon"], path + ".icon", index_url)
        if "repository" in plugin:
            repo = _object(plugin["repository"], path + ".repository")
            entry["repository"] = {"url": _url(repo.get("url"), path + ".repository.url"), **({"directory": _package_path(repo["directory"], path + ".repository.directory")} if "directory" in repo else {})}
        result["plugins"].append(entry)
    return result
