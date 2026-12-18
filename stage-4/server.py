import copy
import json
import os
import re
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


NUMBER = r"(?:0|[1-9][0-9]{0,8})"
VERSION_RE = re.compile(rf"({NUMBER})\.({NUMBER})\.({NUMBER})\Z")
WREN_RE = re.compile(
    rf"({NUMBER})\.({NUMBER})\.({NUMBER})"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?\Z"
)
HERON_RE = re.compile(
    rf"(?:({NUMBER})!)?({NUMBER}(?:\.{NUMBER}){{0,4}})"
    rf"(?:(a|b|rc)({NUMBER})|\.(post|dev)({NUMBER}))?\Z"
)
CRANE_RE = re.compile(
    rf"(?:({NUMBER}):)?([0-9][0-9A-Za-z.+~]*)(?:-([0-9A-Za-z.+~]+))?\Z"
)
ECOSYSTEMS = {"plain", "wren", "heron", "crane"}
SUFFIX_ORDER = {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4, "post": 5}
PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
STATE_PATH = os.environ.get("STATE_PATH", "/data/state.json")
STATE_LOCK = threading.RLock()
STATE = None
TIMELINE_CACHE = {}


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def payload(self):
        return {"error": {"code": self.code, "message": self.message}}


def bad_request(message="The request is invalid."):
    raise ApiError(422, "validation_failed", message)


def not_found():
    raise ApiError(404, "not_found", "The requested resource was not found.")


def empty_state():
    return {
        "format_version": 3,
        "as_of_floor": 0,
        "teams": {},
        "deployments": {},
        "tokens": {},
        "used_tokens": [],
        "token_history": [],
        "releases": {},
        "requirements": {},
        "yanks": [],
        "advisories": {},
        "scans": [],
        "freezes": [],
        "exposures": [],
        "plans": {},
        "idempotency": {},
        "highest_day": 0,
    }


def persist(state):
    directory = os.path.dirname(STATE_PATH) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(state, file, separators=(",", ":"), sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, STATE_PATH)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_state():
    if not os.path.exists(STATE_PATH):
        return empty_state()
    with open(STATE_PATH, "r", encoding="utf-8") as file:
        value = json.load(file)
    if not valid_export_state(value):
        raise RuntimeError("The persisted state file is invalid.")
    return value


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def require_object(value, fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        bad_request()


def require_string(value, pattern=None):
    if not isinstance(value, str) or not value:
        bad_request()
    if pattern is not None and not pattern.fullmatch(value):
        bad_request()
    return value


def require_integer(value, minimum, maximum=None):
    if not is_int(value) or value < minimum or (maximum is not None and value > maximum):
        bad_request()
    return value


def ecosystem_of(value):
    ecosystem = value if value is not None else "plain"
    if not isinstance(ecosystem, str) or ecosystem not in ECOSYSTEMS:
        bad_request()
    return ecosystem


def package_key(ecosystem, package):
    return f"{ecosystem}/{package}"


def split_package_key(key):
    ecosystem, separator, package = key.partition("/")
    if not separator:
        bad_request("The state contains an invalid package key.")
    ecosystem = ecosystem_of(ecosystem)
    require_string(package, PACKAGE_RE)
    return ecosystem, package


def migrate_stage1_state(document):
    if not isinstance(document, dict) or not isinstance(document.get("state"), dict):
        return document
    old = copy.deepcopy(document["state"])
    if old.get("format_version") != 1 or "yanks" in old or "freezes" in old:
        return document
    old.setdefault("yanks", [])
    old.setdefault("freezes", [])
    old["releases"] = {
        package_key("plain", package): versions
        for package, versions in old.get("releases", {}).items()
    }
    for advisory in old.get("advisories", {}).values():
        advisory["ecosystem"] = "plain"
        advisory["package_key"] = package_key("plain", advisory["package"])
    for deployment in old.get("deployments", {}).values():
        deployment["base_criticality"] = deployment["criticality"]
        deployment["base_windows"] = copy.deepcopy(deployment["windows"])
        deployment["packages"] = {
            package_key("plain", package): version
            for package, version in deployment["packages"].items()
        }
    for scan in old.get("scans", []):
        for item in scan.get("packages", []):
            item["ecosystem"] = "plain"
    for exposure in old.get("exposures", []):
        exposure["ecosystem"] = "plain"
        exposure["package_key"] = package_key("plain", exposure["package"])
    for plan in old.get("plans", {}).values():
        for upgrade in plan.get("upgrades", []):
            upgrade["ecosystem"] = "plain"
            upgrade["package_key"] = package_key("plain", upgrade["package"])
    old["format_version"] = 2
    return {"format": "exposure-state-v1", "state": old}


def migrate_stage2_state(document):
    if not isinstance(document, dict) or not isinstance(document.get("state"), dict):
        return document
    old = copy.deepcopy(document["state"])
    if old.get("format_version") != 2:
        return document
    old["format_version"] = 3
    old["as_of_floor"] = old.get("highest_day", 0)
    old["requirements"] = {
        package: {version: [] for version in versions}
        for package, versions in old.get("releases", {}).items()
    }
    for deployment in old.get("deployments", {}).values():
        if "base_criticality" not in deployment:
            deployment["base_criticality"] = deployment["criticality"]
            deployment["base_windows"] = copy.deepcopy(deployment["windows"])
    return {"format": "exposure-state-v1", "state": old}


def initialize_stage4_state(state):
    if state.get("format_version") == 4:
        return state
    state["as_of_floor"] = state["highest_day"]
    base = copy.deepcopy(state)
    state["format_version"] = 4
    state["history_base"] = base
    state["history_events"] = []
    state["acceptances"] = []
    for advisory in state["advisories"].values():
        advisory.setdefault("amended_day", None)
        advisory.setdefault("withdrawn_day", None)
    return state


def timeline_state(state, as_of, known=None):
    if state.get("format_version") != 4:
        return state
    cache_key = (id(state), as_of, known)
    cached = TIMELINE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    base = copy.deepcopy(state["history_base"])
    view = initialize_stage4_state(base)
    view["history_base"] = copy.deepcopy(state["history_base"])
    view["history_events"] = []
    view["acceptances"] = []
    view["releases"] = copy.deepcopy(state["releases"])
    view["requirements"] = copy.deepcopy(state["requirements"])
    view["yanks"] = copy.deepcopy(state["yanks"])
    view["freezes"] = copy.deepcopy(state["freezes"])
    events = state["history_events"]
    cutoff = None
    if known is not None:
        cutoff = min((event["sequence"] for event in events
                      if event["request_day"] > known), default=None)
    relevant = [
        event for event in events
        if event["event_day"] <= as_of
        and (cutoff is None or event["sequence"] < cutoff)
    ]
    for event in sorted(relevant, key=lambda one: (one["event_day"], one["sequence"])):
        actor = event["actor"]
        principal = ({"kind": "team", "team_id": actor[5:], "actor": actor}
                     if actor.startswith("team:") else {"kind": actor, "actor": actor})
        if event["path"] == "/acceptances":
            body = event["body"]
            view["acceptances"].append({
                "deployment_id": body["deployment_id"],
                "advisory_id": body["advisory_id"],
                "from": body["day"],
                "until": body["until"],
                "day": body["day"],
            })
        elif event["path"] in ("/releases", "/tokens", "/yanks", "/freezes", "/plans"):
            continue
        else:
            body = copy.deepcopy(event["body"])
            perform_operation(view, event["path"], body, principal)
    view["highest_day"] = state["highest_day"]
    if len(TIMELINE_CACHE) >= 16:
        TIMELINE_CACHE.clear()
    TIMELINE_CACHE[cache_key] = view
    return view


def parse_version(ecosystem, value):
    if not isinstance(value, str) or len(value) > 64 or not value.isascii():
        bad_request()
    if ecosystem == "plain":
        match = VERSION_RE.fullmatch(value)
        if match is not None:
            return tuple(int(component) for component in match.groups())
    elif ecosystem == "wren":
        match = WREN_RE.fullmatch(value)
        if match is not None:
            core = tuple(int(component) for component in match.groups()[:3])
            prerelease = match.group(4)
            identifiers = []
            if prerelease is not None:
                for identifier in prerelease.split("."):
                    if identifier.isdigit():
                        if not re.fullmatch(NUMBER, identifier):
                            bad_request()
                        identifiers.append((1, int(identifier)))
                    else:
                        identifiers.append((0, identifier))
            return core, prerelease is None, tuple(identifiers)
    elif ecosystem == "heron":
        match = HERON_RE.fullmatch(value)
        if match is not None:
            epoch, release, pre, pre_n, other, other_n = match.groups()
            components = [int(component) for component in release.split(".")]
            while components and components[-1] == 0:
                components.pop()
            suffix, suffix_n = (pre, pre_n) if pre else (other, other_n)
            return (int(epoch or 0), tuple(components),
                    SUFFIX_ORDER[suffix], int(suffix_n or 0))
    elif ecosystem == "crane":
        match = CRANE_RE.fullmatch(value)
        if match is not None:
            epoch, upstream, revision = match.groups()
            if re.search(r"[0-9]{10}", upstream + (revision or "")):
                bad_request()
            return int(epoch or 0), crane_part(upstream), crane_part(revision or "0")
    bad_request()


def crane_part(text):
    result = []
    for letters, digits in re.findall(r"([^0-9]*)([0-9]*)", text):
        if not letters and not digits:
            continue
        order = []
        for character in letters:
            if character == "~":
                order.append(-1)
            elif character == ".":
                order.append(300)
            elif character == "+":
                order.append(301)
            else:
                order.append(ord(character) + 10)
        result.append((tuple(order + [0]), int(digits or 0)))
    result.append(((0,), 0))
    return tuple(result)


def same_version(ecosystem, left, right):
    return parse_version(ecosystem, left) == parse_version(ecosystem, right)


def find_release(state, key, version):
    for recorded, release in state["releases"].get(key, {}).items():
        if same_version(key.split("/", 1)[0], recorded, version):
            return recorded, release
    return None, None


def validate_requirements(ecosystem, package, value):
    if not isinstance(value, list) or len(value) > 10:
        bad_request()
    seen = set()
    requirements = []
    for requirement in value:
        require_object(requirement, {"package", "range"})
        name = require_string(requirement["package"], PACKAGE_RE)
        if name == package or name in seen:
            bad_request()
        seen.add(name)
        bounds = requirement["range"]
        if not isinstance(bounds, dict) or set(bounds) != {"introduced", "fixed"}:
            bad_request()
        bounds = validate_ranges(ecosystem, [bounds])[0]
        requirements.append({"package": name, "range": bounds})
    return requirements


def requirements_for(state, package, version):
    recorded, _ = find_release(state, package, version)
    if recorded is None:
        return []
    return state["requirements"].get(package, {}).get(recorded, [])


def package_tops(state, running):
    edges = {
        key: [package_key(key.split("/", 1)[0], requirement["package"])
              for requirement in requirements_for(state, key, version)
              if package_key(key.split("/", 1)[0], requirement["package"]) in running]
        for key, version in running.items()
    }
    required = {dependency for dependencies in edges.values() for dependency in dependencies}
    via = {key: set() for key in running}
    for top in sorted(set(running) - required):
        seen, stack = set(), [top]
        while stack:
            key = stack.pop()
            if key in seen:
                continue
            seen.add(key)
            via[key].add(key.split("/", 1)[1] if key == top else top.split("/", 1)[1])
            stack.extend(edges[key])
    return {key: sorted(names) for key, names in via.items()}


def is_yanked(state, key, version, day=None):
    ecosystem = key.split("/", 1)[0]
    return any(yank["package_key"] == key and (day is None or yank["day"] <= day)
               and same_version(ecosystem, yank["version"], version)
               for yank in state["yanks"])


def validate_ranges(ecosystem, value):
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        bad_request()
    ranges = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"introduced", "fixed"}:
            bad_request()
        introduced = item["introduced"]
        fixed = item["fixed"]
        introduced_key = None if introduced is None else parse_version(ecosystem, introduced)
        fixed_key = None if fixed is None else parse_version(ecosystem, fixed)
        if introduced_key is not None and fixed_key is not None and introduced_key >= fixed_key:
            bad_request()
        ranges.append({"introduced": introduced, "fixed": fixed})
    return ranges


def version_in_ranges(ecosystem, version, ranges):
    version_key = parse_version(ecosystem, version)
    for one in ranges:
        introduced = None if one["introduced"] is None else parse_version(ecosystem, one["introduced"])
        fixed = None if one["fixed"] is None else parse_version(ecosystem, one["fixed"])
        if (introduced is None or version_key >= introduced) and (fixed is None or version_key < fixed):
            return True
    return False


def validate_windows(value):
    if not isinstance(value, list) or not value:
        bad_request()
    if any(not is_int(day) or day < 0 or day > 6 for day in value):
        bad_request()
    if len(set(value)) != len(value):
        bad_request()
    return sorted(value)


def validate_reset(body):
    require_object(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
    if not isinstance(body["teams"], list) or not isinstance(body["deployments"], list):
        bad_request()
    state = empty_state()
    all_tokens = []
    for row in body["teams"]:
        require_object(row, {"team_id", "token"})
        team_id = require_string(row["team_id"], ID_RE)
        token = require_string(row["token"])
        if team_id in state["teams"]:
            bad_request()
        state["teams"][team_id] = {}
        state["tokens"][f"team:{team_id}"] = token
        all_tokens.append(token)
    for role, field in (("feed", "feed_token"), ("scanner", "scanner_token"), ("ops", "ops_token")):
        token = require_string(body[field])
        state["tokens"][role] = token
        all_tokens.append(token)
    if len(set(all_tokens)) != len(all_tokens):
        bad_request()
    state["used_tokens"] = sorted(all_tokens)
    state["token_history"] = [
        {"actor": actor, "token": token, "day": 0}
        for actor, token in sorted(state["tokens"].items())
    ]
    for row in body["deployments"]:
        require_object(row, {"deployment_id", "team_id", "criticality", "windows"})
        deployment_id = require_string(row["deployment_id"], ID_RE)
        team_id = require_string(row["team_id"], ID_RE)
        if deployment_id in state["deployments"] or team_id not in state["teams"]:
            bad_request()
        state["deployments"][deployment_id] = {
            "deployment_id": deployment_id,
            "team_id": team_id,
            "criticality": require_integer(row["criticality"], 1, 5),
            "windows": validate_windows(row["windows"]),
            "base_criticality": require_integer(row["criticality"], 1, 5),
            "base_windows": validate_windows(row["windows"]),
            "packages": {},
            "last_scan_day": None,
            "changes": [],
        }
    return state


def valid_export_state(document):
    if not isinstance(document, dict):
        return False
    if document.get("format_version") == 4:
        expected = {
            "format_version", "as_of_floor", "teams", "deployments", "tokens", "used_tokens",
            "token_history", "releases", "requirements", "yanks", "advisories", "scans",
            "freezes", "exposures", "plans", "idempotency", "highest_day", "history_base",
            "history_events", "acceptances",
        }
        if set(document) != expected:
            return False
        current = copy.deepcopy(document)
        history_base = current.pop("history_base")
        history_events = current.pop("history_events")
        acceptances = current.pop("acceptances")
        current["format_version"] = 3
        for advisory in current.get("advisories", {}).values():
            if isinstance(advisory, dict):
                advisory.pop("amended_day", None)
                advisory.pop("withdrawn_day", None)
        for exposure in current.get("exposures", []):
            advisory = current.get("advisories", {}).get(exposure.get("advisory_id"))
            if isinstance(advisory, dict) and is_int(exposure.get("opened_day")):
                severity = advisory["severity"]
                fix_days = (7 if severity >= 90 else 30 if severity >= 70 else
                            90 if severity >= 40 else 180)
                exposure["fix_by"] = exposure["opened_day"] + fix_days
        if (not isinstance(history_base, dict) or history_base.get("format_version") != 3
                or not valid_export_state(history_base)
                or not valid_export_state(current)
                or not isinstance(history_events, list)
                or not isinstance(acceptances, list)):
            return False
        if history_base["highest_day"] > document["as_of_floor"]:
            return False
        for index, event in enumerate(history_events, start=1):
            try:
                require_object(event, {
                    "sequence", "request_day", "event_day", "path", "body", "actor",
                })
                if event["sequence"] != index:
                    return False
                request_day = require_integer(event["request_day"], 0, document["highest_day"])
                event_day = require_integer(event["event_day"], 0, request_day)
                path = require_string(event["path"])
                body = event["body"]
                actor = require_string(event["actor"])
                if not isinstance(body, dict) or body.get("day") != request_day:
                    return False
                if event_day != (body.get("since", request_day)
                                 if re.fullmatch(r"/advisories/[^/]+/exploited", path)
                                 else request_day):
                    return False
                if (path not in ("/releases", "/advisories", "/plans", "/tokens", "/yanks",
                                 "/freezes", "/acceptances")
                        and not re.fullmatch(
                            r"/(?:advisories/[^/]+/(?:exploited|amendments|withdrawal)"
                            r"|deployments/[^/]+/(?:scans|changes))", path)):
                    return False
                if (actor not in ("feed", "scanner", "ops")
                        and not (actor.startswith("team:")
                                 and actor[5:] in history_base["teams"])):
                    return False
                if (re.fullmatch(r"/deployments/[^/]+/scans", path)
                        and request_day < document["as_of_floor"]):
                    if request_day < document["as_of_floor"]:
                        return False
            except (ApiError, KeyError, TypeError, ValueError):
                return False
        for acceptance in acceptances:
            try:
                require_object(acceptance, {
                    "deployment_id", "advisory_id", "from", "until", "day",
                })
                if (acceptance["deployment_id"] not in current["deployments"]
                        or acceptance["advisory_id"] not in current["advisories"]):
                    return False
                require_integer(acceptance["day"], 0, document["highest_day"])
                require_integer(acceptance["from"], acceptance["day"])
                require_integer(acceptance["until"], acceptance["from"])
            except (ApiError, KeyError, TypeError, ValueError):
                return False
        return True
    expected = {
        "format_version", "as_of_floor", "teams", "deployments", "tokens", "used_tokens",
        "token_history", "releases", "requirements", "yanks", "advisories", "scans",
        "freezes", "exposures", "plans", "idempotency", "highest_day",
    }
    if (set(document) != expected or not is_int(document.get("format_version"))
            or document.get("format_version") != 3):
        return False
    if not all(isinstance(document.get(key), dict) for key in
               ("teams", "deployments", "tokens", "releases", "requirements", "advisories",
                "plans", "idempotency")):
        return False
    if not isinstance(document.get("used_tokens"), list) or not all(
        isinstance(token, str) and token for token in document["used_tokens"]
    ):
        return False
    if (len(set(document["used_tokens"])) != len(document["used_tokens"])
            or not is_int(document.get("highest_day")) or document["highest_day"] < 0
            or not is_int(document.get("as_of_floor"))
            or not 0 <= document["as_of_floor"] <= document["highest_day"]
            or not isinstance(document.get("token_history"), list)
            or not isinstance(document.get("scans"), list)
            or not isinstance(document.get("exposures"), list)):
        return False
    try:
        teams = document["teams"]
        for team_id, team in teams.items():
            if not ID_RE.fullmatch(team_id) or team != {}:
                return False

        tokens = document["tokens"]
        if (not {"feed", "scanner", "ops"}.issubset(tokens)
                or any(not isinstance(token, str) or not token for token in tokens.values())):
            return False
        if {actor[5:] for actor in tokens if isinstance(actor, str) and actor.startswith("team:")} != set(teams):
            return False
        if len(set(tokens.values())) != len(tokens.values()):
            return False
        if any(token not in document["used_tokens"] for token in tokens.values()):
            return False
        for actor in tokens:
            if not isinstance(actor, str):
                return False
            if actor not in ("feed", "scanner", "ops"):
                if not actor.startswith("team:") or actor[5:] not in teams:
                    return False
        historical_tokens = set()
        for event in document["token_history"]:
            require_object(event, {"actor", "token", "day"})
            actor = event["actor"]
            if not isinstance(actor, str):
                return False
            require_string(event["token"])
            require_integer(event["day"], 0)
            if event["day"] > document["highest_day"]:
                return False
            if actor not in tokens and not (actor.startswith("team:") and actor[5:] in teams):
                return False
            if event["token"] in historical_tokens or event["token"] not in document["used_tokens"]:
                return False
            historical_tokens.add(event["token"])
        if historical_tokens != set(document["used_tokens"]):
            return False

        deployments = document["deployments"]
        for deployment_id, deployment in deployments.items():
            if not ID_RE.fullmatch(deployment_id):
                return False
            require_object(deployment, {
                "deployment_id", "team_id", "criticality", "windows", "packages",
                "last_scan_day", "changes", "base_criticality", "base_windows",
            })
            if deployment["deployment_id"] != deployment_id or deployment["team_id"] not in teams:
                return False
            require_integer(deployment["criticality"], 1, 5)
            validate_windows(deployment["windows"])
            require_integer(deployment["base_criticality"], 1, 5)
            validate_windows(deployment["base_windows"])
            if not isinstance(deployment["packages"], dict):
                return False
            for package, version in deployment["packages"].items():
                ecosystem, _ = split_package_key(package)
                parse_version(ecosystem, version)
            scan_day = deployment["last_scan_day"]
            if scan_day is not None:
                require_integer(scan_day, 0)
                if scan_day > document["highest_day"]:
                    return False
            if not isinstance(deployment["changes"], list):
                return False
            last_change_day = -1
            for change in deployment["changes"]:
                if not isinstance(change, dict) or set(change) - {"day", "criticality", "windows"}:
                    return False
                if "day" not in change or not ({"criticality", "windows"} & set(change)):
                    return False
                require_integer(change["day"], 0)
                if change["day"] > document["highest_day"]:
                    return False
                if change["day"] < last_change_day:
                    return False
                last_change_day = change["day"]
                if "criticality" in change:
                    require_integer(change["criticality"], 1, 5)
                if "windows" in change:
                    validate_windows(change["windows"])

        releases = document["releases"]
        for package, versions in releases.items():
            ecosystem, _ = split_package_key(package)
            if not isinstance(versions, dict):
                return False
            for version, release_day in versions.items():
                parse_version(ecosystem, version)
                require_integer(release_day, 0)
                if release_day > document["highest_day"]:
                    return False
        requirements = document["requirements"]
        if set(requirements) != set(releases):
            return False
        for package, versions in releases.items():
            ecosystem, package_name = split_package_key(package)
            recorded_requirements = requirements.get(package)
            if not isinstance(recorded_requirements, dict) or set(recorded_requirements) != set(versions):
                return False
            for required in recorded_requirements.values():
                validate_requirements(ecosystem, package_name, required)

        advisories = document["advisories"]
        for advisory_id, advisory in advisories.items():
            require_string(advisory_id, ID_RE)
            require_object(advisory, {
                "advisory_id", "ecosystem", "package", "package_key", "ranges", "severity", "likelihood",
                "published_day", "exploited_day",
            })
            if advisory["advisory_id"] != advisory_id:
                return False
            require_string(advisory["package"], PACKAGE_RE)
            ecosystem = ecosystem_of(advisory["ecosystem"])
            if advisory["package_key"] != package_key(ecosystem, advisory["package"]):
                return False
            validate_ranges(ecosystem, advisory["ranges"])
            require_integer(advisory["severity"], 0, 100)
            require_integer(advisory["likelihood"], 0, 1000)
            require_integer(advisory["published_day"], 0)
            if advisory["published_day"] > document["highest_day"]:
                return False
            if advisory["exploited_day"] is not None:
                require_integer(advisory["exploited_day"], 0)
                if advisory["exploited_day"] > document["highest_day"]:
                    return False

        for scan in document["scans"]:
            require_object(scan, {"deployment_id", "day", "packages"})
            if scan["deployment_id"] not in deployments or not isinstance(scan["packages"], list):
                return False
            require_integer(scan["day"], 0)
            if scan["day"] > document["highest_day"]:
                return False
            packages_seen = set()
            for package in scan["packages"]:
                if (not isinstance(package, dict)
                        or set(package) - {"ecosystem", "package", "version"}
                        or not {"ecosystem", "package", "version"}.issubset(package)):
                    return False
                require_string(package["package"], PACKAGE_RE)
                ecosystem = ecosystem_of(package.get("ecosystem"))
                key = package_key(ecosystem, package["package"])
                parse_version(ecosystem, package["version"])
                if find_release(document, key, package["version"])[0] is None:
                    return False
                if key in packages_seen:
                    return False
                packages_seen.add(key)

        active = set()
        for exposure in document["exposures"]:
            require_object(exposure, {
                "deployment_id", "advisory_id", "ecosystem", "package", "package_key", "version",
                "opened_day", "fix_by", "closed_day",
            })
            did, aid = exposure["deployment_id"], exposure["advisory_id"]
            if did not in deployments or aid not in advisories:
                return False
            ecosystem = ecosystem_of(exposure["ecosystem"])
            key = package_key(ecosystem, exposure["package"])
            if (exposure["package"] != advisories[aid]["package"]
                    or ecosystem != advisories[aid]["ecosystem"] or exposure["package_key"] != key):
                return False
            parse_version(ecosystem, exposure["version"])
            require_integer(exposure["opened_day"], 0)
            require_integer(exposure["fix_by"], exposure["opened_day"])
            if exposure["opened_day"] > document["highest_day"]:
                return False
            severity = advisories[aid]["severity"]
            fix_days = 7 if severity >= 90 else 30 if severity >= 70 else 90 if severity >= 40 else 180
            if exposure["fix_by"] != exposure["opened_day"] + fix_days:
                return False
            closed_day = exposure["closed_day"]
            if closed_day is not None:
                require_integer(closed_day, exposure["opened_day"])
                if closed_day > document["highest_day"]:
                    return False
            else:
                key = (did, aid)
                if key in active:
                    return False
                active.add(key)

        for day_key, plan in document["plans"].items():
            if not isinstance(day_key, str) or not re.fullmatch(r"0|[1-9][0-9]*", day_key):
                return False
            require_object(plan, {"day", "slots", "upgrades"})
            require_integer(plan["day"], 0)
            require_integer(plan["slots"], 0, 1000)
            if plan["day"] != int(day_key) or not isinstance(plan["upgrades"], list):
                return False
            if plan["day"] > document["highest_day"]:
                return False
            pairs = set()
            slot_keys = set()
            for upgrade in plan["upgrades"]:
                require_object(upgrade, {"deployment_id", "ecosystem", "package", "package_key", "version"})
                did, package = upgrade["deployment_id"], upgrade["package"]
                if did not in deployments:
                    return False
                require_string(package, PACKAGE_RE)
                ecosystem = ecosystem_of(upgrade["ecosystem"])
                key = package_key(ecosystem, package)
                if upgrade["package_key"] != key:
                    return False
                parse_version(ecosystem, upgrade["version"])
                released, release_day = find_release(document, key, upgrade["version"])
                if released is None or release_day > plan["day"]:
                    return False
                if is_yanked(document, key, released, plan["day"]):
                    return False
                if (did, key) in pairs:
                    return False
                pairs.add((did, key))
                if ecosystem != "plain":
                    slot_keys.add((key, parse_version(ecosystem, upgrade["version"])))
                else:
                    slot_keys.add((did, key, parse_version(ecosystem, upgrade["version"])))
            if len(slot_keys) > plan["slots"]:
                return False

        if not isinstance(document["yanks"], list) or not isinstance(document["freezes"], list):
            return False
        for yank in document["yanks"]:
            require_object(yank, {"package_key", "version", "day"})
            ecosystem, _ = split_package_key(yank["package_key"])
            parse_version(ecosystem, yank["version"])
            if find_release(document, yank["package_key"], yank["version"])[0] is None:
                return False
            require_integer(yank["day"], 0)
            if yank["day"] > document["highest_day"]:
                return False
        for freeze in document["freezes"]:
            require_object(freeze, {"deployment_id", "from", "until", "day"})
            if freeze["deployment_id"] not in deployments:
                return False
            require_integer(freeze["day"], 0)
            require_integer(freeze["from"], freeze["day"])
            require_integer(freeze["until"], freeze["from"])
            if freeze["day"] > document["highest_day"]:
                return False

        for actor, records in document["idempotency"].items():
            if not isinstance(actor, str) or not isinstance(records, dict):
                return False
            if actor not in ("feed", "scanner", "ops") and not (
                actor.startswith("team:") and actor[5:] in teams
            ):
                return False
            for key, record in records.items():
                if not isinstance(key, str) or not 1 <= len(key) <= 200:
                    return False
                require_object(record, {"request", "status", "body"})
                require_object(record["request"], {"method", "path", "body"})
                if record["request"]["method"] != "POST" or not isinstance(record["request"]["path"], str):
                    return False
                if not isinstance(record["request"]["body"], dict):
                    return False
                require_integer(record["status"], 200, 599)
                if not isinstance(record["body"], dict):
                    return False
        json.dumps(document)
    except (ApiError, KeyError, TypeError, ValueError):
        return False
    return True


def find_actor(state, authorization):
    if not authorization:
        raise ApiError(401, "unauthenticated", "A valid token is required.")
    parts = authorization.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise ApiError(401, "unauthenticated", "A valid token is required.")
    token = parts[1]
    for actor, held_token in state["tokens"].items():
        if token == held_token:
            if actor.startswith("team:"):
                return {"kind": "team", "team_id": actor[5:], "actor": actor}
            return {"kind": actor, "actor": actor}
    raise ApiError(401, "unauthenticated", "A valid token is required.")


def authorized(principal, method, path):
    kind = principal["kind"]
    if method == "POST" and path in ("/releases", "/advisories"):
        return kind == "feed"
    if method == "POST" and path == "/yanks":
        return kind == "feed"
    if method == "POST" and path == "/freezes":
        return kind in ("ops", "team")
    if method == "POST" and re.fullmatch(
            r"/advisories/[^/]+/(?:exploited|amendments|withdrawal)", path):
        return kind == "feed"
    if method == "POST" and path == "/acceptances":
        return kind in ("ops", "team")
    if method == "POST" and re.fullmatch(r"/deployments/[^/]+/scans", path):
        return kind == "scanner"
    if method == "POST" and path in ("/tokens", "/plans"):
        return kind == "ops"
    if method == "POST" and re.fullmatch(r"/deployments/[^/]+/changes", path):
        return kind == "ops"
    if method == "GET" and path == "/summary":
        return kind == "ops"
    if method == "GET" and re.fullmatch(r"/advisories/[^/]+", path):
        return kind == "ops"
    if method == "GET" and path == "/exposures":
        return kind in ("ops", "team")
    if method == "GET" and re.fullmatch(r"/deployments/[^/]+", path):
        return kind in ("ops", "team")
    return False


def ensure_path_ids(state, principal, method, path):
    match = re.fullmatch(r"/deployments/([^/]+)(?:/(scans|changes))?", path)
    if match:
        deployment_id = match.group(1)
        require_string(deployment_id, ID_RE)
        deployment = state["deployments"].get(deployment_id)
        if deployment is None:
            not_found()
        if principal["kind"] == "team" and deployment["team_id"] != principal["team_id"]:
            not_found()
        return
    match = re.fullmatch(r"/advisories/([^/]+)(?:/(?:exploited|amendments|withdrawal))?", path)
    if match:
        advisory_id = match.group(1)
        require_string(advisory_id, ID_RE)
        if advisory_id not in state["advisories"]:
            not_found()
    if path == "/freezes" and method == "POST":
        return


def current_settings(deployment, day):
    criticality = deployment.get("base_criticality", deployment["criticality"])
    windows = deployment.get("base_windows", deployment["windows"])
    for change in deployment["changes"]:
        if change["day"] <= day:
            if "criticality" in change:
                criticality = change["criticality"]
            if "windows" in change:
                windows = change["windows"]
    return criticality, windows


def deployment_packages_at(state, deployment_id, day):
    latest = None
    for scan in state["scans"]:
        if scan["deployment_id"] == deployment_id and scan["day"] <= day:
            latest = scan
    if latest is None:
        return {}, None
    packages = {
        package_key(item["ecosystem"], item["package"]): item["version"]
        for item in latest["packages"]
    }
    return packages, latest["day"]


def deployment_response(deployment):
    return {
        "deployment_id": deployment["deployment_id"],
        "team_id": deployment["team_id"],
        "criticality": deployment["criticality"],
        "windows": list(deployment["windows"]),
        "packages": [
            {"ecosystem": ecosystem, "package": package, "version": version}
            for package_key_value, version in sorted(deployment["packages"].items())
            for ecosystem, package in [split_package_key(package_key_value)]
        ],
        "last_scan_day": deployment["last_scan_day"],
    }


def matching_exposure(state, deployment_id, advisory_id):
    for exposure in reversed(state["exposures"]):
        if (exposure["deployment_id"] == deployment_id
                and exposure["advisory_id"] == advisory_id
                and exposure["closed_day"] is None):
            return exposure
    return None


def exposure_applies(version, advisory):
    return (advisory.get("withdrawn_day") is None
            and version_in_ranges(advisory["ecosystem"], version, advisory["ranges"]))


def open_exposure(state, deployment_id, advisory, version, day):
    fix_days = 7 if advisory["severity"] >= 90 else 30 if advisory["severity"] >= 70 else 90 if advisory["severity"] >= 40 else 180
    state["exposures"].append({
        "deployment_id": deployment_id,
        "advisory_id": advisory["advisory_id"],
        "ecosystem": advisory["ecosystem"],
        "package": advisory["package"],
        "package_key": advisory["package_key"],
        "version": version,
        "opened_day": day,
        "fix_by": day + fix_days,
        "closed_day": None,
    })


def reconcile_deployment(state, deployment, day):
    did = deployment["deployment_id"]
    for advisory in state["advisories"].values():
        version = deployment["packages"].get(advisory["package_key"])
        active = matching_exposure(state, did, advisory["advisory_id"])
        if version is not None and exposure_applies(version, advisory):
            if active is None:
                open_exposure(state, did, advisory, version, day)
            else:
                active["version"] = version
        elif active is not None:
            active["closed_day"] = day


def advisory_response(advisory):
    return {
        "advisory_id": advisory["advisory_id"],
        "ecosystem": advisory["ecosystem"],
        "package": advisory["package"],
        "ranges": copy.deepcopy(advisory["ranges"]),
        "severity": advisory["severity"],
        "likelihood": advisory["likelihood"],
        "published_day": advisory["published_day"],
        "exploited_day": advisory["exploited_day"],
        "amended_day": advisory.get("amended_day"),
        "withdrawn_day": advisory.get("withdrawn_day"),
    }


def fix_by_for(state, exposure, day):
    severity = state["advisories"][exposure["advisory_id"]]["severity"]
    fix_days = 7 if severity >= 90 else 30 if severity >= 70 else 90 if severity >= 40 else 180
    return exposure["opened_day"] + fix_days


def accepted_until(state, deployment_id, advisory_id, day):
    return max((
        acceptance["until"] for acceptance in state.get("acceptances", [])
        if acceptance["deployment_id"] == deployment_id
        and acceptance["advisory_id"] == advisory_id
        and acceptance["from"] <= day <= acceptance["until"]
    ), default=None)


def validate_body_for_path(path, body, state=None):
    if not isinstance(body, dict):
        bad_request()
    if path == "/releases":
        if set(body) - {"ecosystem", "package", "version", "day", "requires"} or not {
            "package", "version", "day"
        }.issubset(body):
            bad_request()
        ecosystem = ecosystem_of(body.get("ecosystem"))
        require_string(body["package"], PACKAGE_RE)
        parse_version(ecosystem, body["version"])
        require_integer(body["day"], 0)
        validate_requirements(ecosystem, body["package"], body.get("requires", []))
    elif path == "/advisories":
        if set(body) - {"ecosystem", "advisory_id", "package", "ranges", "severity", "likelihood", "day"} or not {
            "advisory_id", "package", "ranges", "severity", "likelihood", "day"
        }.issubset(body):
            bad_request()
        ecosystem = ecosystem_of(body.get("ecosystem"))
        require_string(body["advisory_id"], ID_RE)
        require_string(body["package"], PACKAGE_RE)
        validate_ranges(ecosystem, body["ranges"])
        require_integer(body["severity"], 0, 100)
        require_integer(body["likelihood"], 0, 1000)
        require_integer(body["day"], 0)
    elif re.fullmatch(r"/advisories/[^/]+/exploited", path):
        if not isinstance(body, dict) or set(body) - {"day", "since"} or "day" not in body:
            bad_request()
        require_integer(body["day"], 0)
        if "since" in body:
            require_integer(body["since"], 0, body["day"])
    elif re.fullmatch(r"/advisories/[^/]+/amendments", path):
        if (not isinstance(body, dict) or set(body) - {"day", "ranges", "severity"}
                or "day" not in body or not ({"ranges", "severity"} & set(body))):
            bad_request()
        require_integer(body["day"], 0)
        advisory_id = path.split("/")[2]
        advisory = state["advisories"].get(advisory_id) if state is not None else None
        if "ranges" in body:
            if advisory is None:
                bad_request()
            validate_ranges(advisory["ecosystem"], body["ranges"])
        if "severity" in body:
            require_integer(body["severity"], 0, 100)
    elif re.fullmatch(r"/advisories/[^/]+/withdrawal", path):
        require_object(body, {"day"})
        require_integer(body["day"], 0)
    elif re.fullmatch(r"/deployments/[^/]+/scans", path):
        require_object(body, {"day", "packages"})
        require_integer(body["day"], 0)
        if not isinstance(body["packages"], list):
            bad_request()
        seen = set()
        for item in body["packages"]:
            if not isinstance(item, dict) or set(item) - {"ecosystem", "package", "version"} or not {
                "package", "version"
            }.issubset(item):
                bad_request()
            ecosystem = ecosystem_of(item.get("ecosystem"))
            require_string(item["package"], PACKAGE_RE)
            parse_version(ecosystem, item["version"])
            key = package_key(ecosystem, item["package"])
            if key in seen:
                bad_request()
            seen.add(key)
    elif re.fullmatch(r"/deployments/[^/]+/changes", path):
        if not isinstance(body, dict) or set(body) - {"day", "criticality", "windows"}:
            bad_request()
        if "day" not in body or not ({"criticality", "windows"} & set(body)):
            bad_request()
        require_integer(body["day"], 0)
        if "criticality" in body:
            require_integer(body["criticality"], 1, 5)
        if "windows" in body:
            validate_windows(body["windows"])
    elif path == "/plans":
        require_object(body, {"day", "slots"})
        require_integer(body["day"], 0)
        require_integer(body["slots"], 0, 1000)
    elif path == "/tokens":
        validate_token_body(body)
    elif path == "/yanks":
        if set(body) - {"ecosystem", "package", "version", "day"} or not {
            "package", "version", "day"
        }.issubset(body):
            bad_request()
        ecosystem = ecosystem_of(body.get("ecosystem"))
        require_string(body["package"], PACKAGE_RE)
        parse_version(ecosystem, body["version"])
        require_integer(body["day"], 0)
    elif path == "/freezes":
        require_object(body, {"deployment_id", "from", "until", "day"})
        require_string(body["deployment_id"], ID_RE)
        require_integer(body["day"], 0)
        require_integer(body["from"], body["day"])
        require_integer(body["until"], body["from"])
    elif path == "/acceptances":
        require_object(body, {"deployment_id", "advisory_id", "until", "day"})
        require_string(body["deployment_id"], ID_RE)
        require_string(body["advisory_id"], ID_RE)
        require_integer(body["day"], 0)
        require_integer(body["until"], body["day"])
    else:
        bad_request()


def validate_token_body(body):
    if not isinstance(body, dict):
        bad_request()
    role = body.get("role")
    if role in ("feed", "scanner", "ops") and set(body) == {"role", "token", "day"}:
        pass
    elif role == "team" and set(body) == {"role", "team_id", "token", "day"}:
        require_string(body["team_id"], ID_RE)
    elif "role" not in body and set(body) == {"team_id", "token", "day"}:
        require_string(body["team_id"], ID_RE)
        body["role"] = "team"
    else:
        bad_request()
    require_string(body["token"])
    require_integer(body["day"], 0)


def get_exposure_view(state, exposure, as_of=None):
    advisory = state["advisories"][exposure["advisory_id"]]
    day = state["highest_day"] if as_of is None else as_of
    running, _ = deployment_packages_at(state, exposure["deployment_id"], day)
    version = running.get(exposure["package_key"], exposure["version"])
    via = package_tops(state, running).get(exposure["package_key"], [])
    fix_by = fix_by_for(state, exposure, day)
    accepted = accepted_until(state, exposure["deployment_id"], exposure["advisory_id"], day)
    return {
        "deployment_id": exposure["deployment_id"],
        "advisory_id": exposure["advisory_id"],
        "ecosystem": exposure["ecosystem"],
        "package": exposure["package"],
        "version": version,
        "opened_day": exposure["opened_day"],
        "fix_by": fix_by,
        "exploited": advisory["exploited_day"] is not None and advisory["exploited_day"] <= day,
        "overdue": day > fix_by and accepted is None,
        "via": via,
        "accepted_until": accepted,
    }


def upgrade_cost(upgrades):
    shared = {
        (upgrade["package_key"], parse_version(upgrade["ecosystem"], upgrade["version"]))
        for upgrade in upgrades if upgrade["ecosystem"] != "plain"
    }
    return len(shared) + sum(upgrade["ecosystem"] == "plain" for upgrade in upgrades)


def broken_requirement(state, deployment_id, upgrades):
    running = dict(state["deployments"][deployment_id]["packages"])
    moved = set()
    for upgrade in upgrades:
        if upgrade["deployment_id"] == deployment_id:
            running[upgrade["package_key"]] = upgrade["version"]
            moved.add(upgrade["package_key"])
    for key in sorted(running):
        version = running[key]
        ecosystem = key.split("/", 1)[0]
        for requirement in requirements_for(state, key, version):
            dependency = package_key(ecosystem, requirement["package"])
            if key not in moved and dependency not in moved:
                continue
            actual = running.get(dependency)
            if actual is None or not version_in_ranges(ecosystem, actual, [requirement["range"]]):
                return key, dependency, requirement["range"]
    return None


def newer_releases(state, deployment_id, key, day, excluded):
    current = state["deployments"][deployment_id]["packages"].get(key)
    if current is None or (deployment_id, key) in excluded:
        return []
    ecosystem = key.split("/", 1)[0]
    current_order = parse_version(ecosystem, current)
    candidates = []
    for version, release_day in state["releases"].get(key, {}).items():
        if release_day <= day and not is_yanked(state, key, version, day):
            version_order = parse_version(ecosystem, version)
            if version_order > current_order:
                candidates.append((version_order, version))
    candidates.sort(key=lambda item: item[0])
    return [version for _, version in candidates]


def closing_upgrades(state, upgrades, slots, done, deployment_id, target_versions, key, day,
                     fewest=False):
    seen = set()
    current_versions = newer_releases(state, deployment_id, key, day, done)
    target_versions = [version for version in target_versions if version in current_versions]

    def search(chosen):
        signature = tuple(sorted(chosen.items()))
        if signature in seen:
            return None
        seen.add(signature)
        extra = []
        for package_key_value, version in chosen.items():
            ecosystem, package = split_package_key(package_key_value)
            extra.append({
                "deployment_id": deployment_id, "ecosystem": ecosystem, "package": package,
                "package_key": package_key_value, "version": version,
            })
        if upgrade_cost(upgrades + extra) > slots:
            return None
        problem = broken_requirement(state, deployment_id, upgrades + extra)
        if problem is None:
            return extra
        holder, dependency, wanted = problem
        excluded = done | {(deployment_id, package) for package in chosen}
        options = [
            (dependency, version)
            for version in newer_releases(state, deployment_id, dependency, day, excluded)
            if version_in_ranges(dependency.split("/", 1)[0], version, [wanted])
        ]
        options.extend(
            (holder, version)
            for version in newer_releases(state, deployment_id, holder, day, excluded)
        )
        for package, version in options:
            found = search({**chosen, package: version})
            if found:
                return found
        return None

    solutions = []
    for version in target_versions:
        found = search({key: version})
        if found is not None:
            if not fewest:
                return found
            solutions.append(found)
            shortest = min(len(solution) for solution in solutions)
            if shortest == 1:
                break
    return min(solutions, key=len) if solutions else None


def make_plan(state, body):
    day, slots = body["day"], body["slots"]
    if str(day) in state["plans"]:
        raise ApiError(409, "already_planned", "A plan already exists for this day.")
    ranked = []
    for exposure in state["exposures"]:
        if exposure["closed_day"] is not None:
            continue
        deployment = state["deployments"][exposure["deployment_id"]]
        criticality, windows = current_settings(deployment, day)
        if day % 7 not in windows:
            continue
        if any(freeze["deployment_id"] == deployment["deployment_id"]
               and freeze["from"] <= day <= freeze["until"] for freeze in state["freezes"]):
            continue
        if accepted_until(state, exposure["deployment_id"], exposure["advisory_id"], day) is not None:
            continue
        advisory = state["advisories"][exposure["advisory_id"]]
        exploited = advisory["exploited_day"] is not None and advisory["exploited_day"] <= day
        weight = criticality * advisory["severity"] * (10 if exploited else 1)
        if day > fix_by_for(state, exposure, day):
            weight *= 5
        ranked.append(((-weight, exposure["deployment_id"], exposure["advisory_id"]), exposure))
    ranked.sort(key=lambda pair: pair[0])
    upgrades = []
    done = set()

    def targets_for(exposure):
        key, ecosystem = exposure["package_key"], exposure["ecosystem"]
        current = state["deployments"][exposure["deployment_id"]]["packages"].get(key)
        if current is None:
            return []
        current_order = parse_version(ecosystem, current)
        advisory = state["advisories"][exposure["advisory_id"]]
        candidates = [
            (parse_version(ecosystem, version), version)
            for version, release_day in state["releases"].get(key, {}).items()
            if release_day <= day and not is_yanked(state, key, version, day)
            and parse_version(ecosystem, version) > current_order
            and not version_in_ranges(ecosystem, version, advisory["ranges"])
        ]
        candidates.sort(key=lambda item: item[0])
        return [version for _, version in candidates]

    while True:
        added = False
        for _, exposure in ranked:
            deployment_id, key = exposure["deployment_id"], exposure["package_key"]
            pair = (deployment_id, key)
            if pair in done:
                continue
            for target in targets_for(exposure):
                candidate = {
                    "deployment_id": deployment_id, "ecosystem": exposure["ecosystem"],
                    "package": exposure["package"], "package_key": key, "version": target,
                }
                if upgrade_cost(upgrades + [candidate]) <= slots and \
                        broken_requirement(state, deployment_id, upgrades + [candidate]) is None:
                    upgrades.append(candidate)
                    done.add(pair)
                    added = True
                    break
        if added:
            continue

        bundled = False
        for _, exposure in ranked:
            deployment_id, key = exposure["deployment_id"], exposure["package_key"]
            if (deployment_id, key) in done:
                continue
            additions = closing_upgrades(
                state, upgrades, slots, done, deployment_id, targets_for(exposure), key, day,
                fewest=True,
            )
            if additions:
                upgrades.extend(additions)
                done.update((deployment_id, upgrade["package_key"]) for upgrade in additions)
                bundled = True
                break
        if not bundled:
            break
    plan = {"day": day, "slots": slots, "upgrades": upgrades}
    state["plans"][str(day)] = copy.deepcopy(plan)
    response_plan = {
        "day": day,
        "slots": slots,
        "upgrades": [
            {name: upgrade[name] for name in ("deployment_id", "ecosystem", "package", "version")}
            for upgrade in upgrades
        ],
    }
    return 201, {"plan": response_plan}


def perform_operation(state, path, body, principal):
    day = body["day"]
    if path == "/releases":
        ecosystem = ecosystem_of(body.get("ecosystem"))
        package, version = body["package"], body["version"]
        key = package_key(ecosystem, package)
        versions = state["releases"].setdefault(key, {})
        existing, _ = find_release(state, key, version)
        if existing is not None:
            raise ApiError(409, "already_released", "That package version has already been released.")
        versions[version] = day
        requires = validate_requirements(ecosystem, package, body.get("requires", []))
        state["requirements"].setdefault(key, {})[version] = requires
        return 201, {"release": {
            "ecosystem": ecosystem, "package": package, "version": version, "day": day,
            "requires": copy.deepcopy(requires),
        }}
    if path == "/advisories":
        advisory_id = body["advisory_id"]
        if advisory_id in state["advisories"]:
            raise ApiError(409, "already_exists", "That advisory already exists.")
        ecosystem = ecosystem_of(body.get("ecosystem"))
        advisory = {
            "advisory_id": advisory_id,
            "ecosystem": ecosystem,
            "package": body["package"],
            "package_key": package_key(ecosystem, body["package"]),
            "ranges": copy.deepcopy(body["ranges"]),
            "severity": body["severity"],
            "likelihood": body["likelihood"],
            "published_day": day,
            "exploited_day": None,
            "amended_day": None,
            "withdrawn_day": None,
        }
        state["advisories"][advisory_id] = advisory
        for deployment in state["deployments"].values():
            version = deployment["packages"].get(advisory["package_key"])
            if version is not None and exposure_applies(version, advisory):
                open_exposure(state, deployment["deployment_id"], advisory, version, day)
        return 201, {"advisory": advisory_response(advisory)}
    match = re.fullmatch(r"/advisories/([^/]+)/exploited", path)
    if match:
        advisory = state["advisories"][match.group(1)]
        if advisory.get("withdrawn_day") is not None:
            raise ApiError(409, "withdrawn", "That advisory has been withdrawn.")
        if advisory["exploited_day"] is not None:
            raise ApiError(409, "already_exploited", "That advisory is already flagged as exploited.")
        exploited_day = body.get("since", day)
        if exploited_day < advisory["published_day"]:
            raise ApiError(409, "before_publication", "Exploitation cannot precede publication.")
        advisory["exploited_day"] = exploited_day
        return 200, {"advisory": advisory_response(advisory)}
    match = re.fullmatch(r"/advisories/([^/]+)/amendments", path)
    if match:
        advisory = state["advisories"][match.group(1)]
        if advisory.get("withdrawn_day") is not None:
            raise ApiError(409, "withdrawn", "That advisory has been withdrawn.")
        if "ranges" in body:
            advisory["ranges"] = copy.deepcopy(body["ranges"])
        if "severity" in body:
            advisory["severity"] = body["severity"]
        advisory["amended_day"] = day
        for deployment in state["deployments"].values():
            reconcile_deployment(state, deployment, day)
        return 200, {"advisory": advisory_response(advisory)}
    match = re.fullmatch(r"/advisories/([^/]+)/withdrawal", path)
    if match:
        advisory = state["advisories"][match.group(1)]
        if advisory.get("withdrawn_day") is not None:
            raise ApiError(409, "withdrawn", "That advisory has been withdrawn.")
        advisory["withdrawn_day"] = day
        for deployment in state["deployments"].values():
            reconcile_deployment(state, deployment, day)
        return 200, {"advisory": advisory_response(advisory)}
    match = re.fullmatch(r"/deployments/([^/]+)/scans", path)
    if match:
        deployment = state["deployments"][match.group(1)]
        packages = {}
        for item in body["packages"]:
            ecosystem = ecosystem_of(item.get("ecosystem"))
            key = package_key(ecosystem, item["package"])
            if find_release(state, key, item["version"])[0] is None:
                raise ApiError(409, "unknown_release", "The package version has not been released.")
            packages[key] = item["version"]
        state["scans"].append({
            "deployment_id": deployment["deployment_id"],
            "day": day,
            "packages": [
                {"ecosystem": ecosystem, "package": package, "version": version}
                for key, version in sorted(packages.items())
                for ecosystem, package in [split_package_key(key)]
            ],
        })
        scans = [(index, scan) for index, scan in enumerate(state["scans"])
                 if scan["deployment_id"] == deployment["deployment_id"]]
        _, latest = max(scans, key=lambda pair: (pair[1]["day"], pair[0]))
        deployment["packages"] = {
            package_key(item["ecosystem"], item["package"]): item["version"]
            for item in latest["packages"]
        }
        deployment["last_scan_day"] = max(scan["day"] for _, scan in scans)
        reconcile_deployment(state, deployment, day)
        return 200, {"deployment": deployment_response(deployment)}
    match = re.fullmatch(r"/deployments/([^/]+)/changes", path)
    if match:
        deployment = state["deployments"][match.group(1)]
        change = {"day": day}
        if "criticality" in body:
            deployment["criticality"] = body["criticality"]
            change["criticality"] = body["criticality"]
        if "windows" in body:
            deployment["windows"] = validate_windows(body["windows"])
            change["windows"] = deployment["windows"]
        deployment["changes"].append(change)
        return 200, {"deployment": deployment_response(deployment)}
    if path == "/tokens":
        role = body["role"]
        actor = f"team:{body['team_id']}" if role == "team" else role
        if role == "team" and body["team_id"] not in state["teams"]:
            not_found()
        token = body["token"]
        if token in state["used_tokens"]:
            raise ApiError(409, "token_taken", "That token has already been used.")
        state["used_tokens"].append(token)
        state["tokens"][actor] = token
        state["token_history"].append({"actor": actor, "token": token, "day": day})
        if role == "team":
            result = {"team_id": body["team_id"], "day": day}
        else:
            result = {"role": role, "day": day}
        return 200, {"token": result}
    if path == "/plans":
        return make_plan(state, body)
    if path == "/yanks":
        ecosystem = ecosystem_of(body.get("ecosystem"))
        key = package_key(ecosystem, body["package"])
        released, _ = find_release(state, key, body["version"])
        if released is None:
            raise ApiError(409, "unknown_release", "That package version has not been released.")
        if is_yanked(state, key, released):
            raise ApiError(409, "already_yanked", "That release has already been yanked.")
        state["yanks"].append({"package_key": key, "version": released, "day": day})
        return 200, {"yank": {"ecosystem": ecosystem, "package": body["package"],
                              "version": released, "day": day}}
    if path == "/freezes":
        deployment_id = body["deployment_id"]
        deployment = state["deployments"].get(deployment_id)
        if deployment is None:
            not_found()
        if principal["kind"] == "team" and deployment["team_id"] != principal["team_id"]:
            not_found()
        state["freezes"].append({
            "deployment_id": deployment_id,
            "from": body["from"],
            "until": body["until"],
            "day": day,
        })
        return 201, {"freeze": {
            "deployment_id": deployment_id,
            "from": body["from"],
            "until": body["until"],
            "day": day,
        }}
    if path == "/acceptances":
        deployment_id, advisory_id = body["deployment_id"], body["advisory_id"]
        deployment = state["deployments"].get(deployment_id)
        if (deployment is None or
                (principal["kind"] == "team" and deployment["team_id"] != principal["team_id"])):
            not_found()
        exposure = matching_exposure(state, deployment_id, advisory_id)
        if exposure is None:
            raise ApiError(409, "not_exposed", "The deployment is not exposed to that advisory.")
        acceptance = {
            "deployment_id": deployment_id,
            "advisory_id": advisory_id,
            "from": day,
            "until": body["until"],
            "day": day,
        }
        state.setdefault("acceptances", []).append(acceptance)
        return 201, {"acceptance": {
            "deployment_id": deployment_id,
            "advisory_id": advisory_id,
            "from": day,
            "until": body["until"],
        }}
    bad_request()


def error_response(error):
    if isinstance(error, ApiError):
        return error.status, error.payload()
    return 500, {"error": {"code": "internal_error", "message": "The request could not be completed."}}


def parse_as_of(params, state):
    raw = params.get("as_of", [None])[0]
    if raw is None:
        return None
    if not re.fullmatch(r"[0-9]+", raw):
        bad_request()
    day = int(raw)
    if not state["as_of_floor"] <= day <= state["highest_day"]:
        bad_request()
    return day


def parse_known(params, state, as_of):
    raw = params.get("known", [None])[0]
    if raw is None:
        return None
    if as_of is None or not re.fullmatch(r"[0-9]+", raw):
        bad_request()
    day = int(raw)
    if not as_of <= day <= state["highest_day"]:
        bad_request()
    return day


def deployment_response_at(state, deployment_id, day):
    deployment = state["deployments"][deployment_id]
    criticality, windows = current_settings(deployment, day)
    packages, scan_day = deployment_packages_at(state, deployment_id, day)
    view = copy.deepcopy(deployment)
    view["criticality"] = criticality
    view["windows"] = windows
    view["packages"] = packages
    view["last_scan_day"] = scan_day
    return deployment_response(view)


class ExposureHandler(BaseHTTPRequestHandler):
    server_version = "Exposure/1"

    def log_message(self, fmt, *args):
        return

    def _send(self, status, payload=None):
        if status == 204:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(payload if payload is not None else {}, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            bad_request()
        if length < 0:
            bad_request()
        try:
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            bad_request()

    def _dispatch(self):
        global STATE
        parsed = urlsplit(self.path)
        path = parsed.path
        method = self.command
        with STATE_LOCK:
            try:
                if method == "GET" and path == "/health":
                    self._send(200, {"status": "ok"})
                    return
                if method == "GET" and path == "/dashboard":
                    self._send_html()
                    return
                if path in ("/_test/reset", "/_test/import", "/_test/export"):
                    self._test_endpoint(method, path)
                    return
                principal = find_actor(STATE, self.headers.get("Authorization"))
                if not authorized(principal, method, path):
                    raise ApiError(403, "forbidden", "This caller is not allowed to perform that operation.")
                ensure_path_ids(STATE, principal, method, path)
                if method == "GET":
                    self._get(path, parsed.query, principal)
                    return
                if method != "POST":
                    not_found()
                body = self._read_json()
                validate_body_for_path(path, body, STATE)
                key = self.headers.get("Idempotency-Key")
                if not isinstance(key, str) or not 1 <= len(key) <= 200:
                    bad_request("A valid Idempotency-Key is required.")
                self._idempotent_post(path, body, key, principal)
            except ApiError as error:
                self._send(error.status, error.payload())
            except (OSError, ValueError, TypeError):
                self._send(500, error_response(ApiError(500, "internal_error", "The request could not be completed."))[1])

    def _idempotent_post(self, path, body, key, principal):
        global STATE
        actor = principal["actor"]
        fingerprint = {"method": "POST", "path": path, "body": body}
        cache = STATE["idempotency"].get(actor, {})
        previous = cache.get(key)
        if previous is not None:
            if previous["request"] != fingerprint:
                raise ApiError(409, "idempotency_key_reuse", "That key was already used for a different request.")
            self._send(previous["status"], previous["body"])
            return
        day = body["day"]
        is_scan = re.fullmatch(r"/deployments/[^/]+/scans", path) is not None
        stale = (day < STATE["as_of_floor"] or day < STATE["highest_day"] - 14) \
            if is_scan else day < STATE["highest_day"]
        if stale:
            self._cache_result(actor, key, fingerprint, 409, {
                "error": {"code": "stale_time", "message": "The request day is older than the latest accepted day."}
            })
            return
        candidate = copy.deepcopy(STATE)
        if STATE.get("format_version") == 4 and path in ("/plans", "/acceptances"):
            candidate = copy.deepcopy(timeline_state(STATE, day))
            candidate["history_base"] = copy.deepcopy(STATE["history_base"])
            candidate["history_events"] = copy.deepcopy(STATE["history_events"])
            candidate["idempotency"] = copy.deepcopy(STATE["idempotency"])
            candidate["tokens"] = copy.deepcopy(STATE["tokens"])
            candidate["used_tokens"] = copy.deepcopy(STATE["used_tokens"])
            candidate["token_history"] = copy.deepcopy(STATE["token_history"])
            candidate["plans"] = copy.deepcopy(STATE["plans"])
            candidate["highest_day"] = STATE["highest_day"]
            candidate["as_of_floor"] = STATE["as_of_floor"]
        try:
            status, payload = perform_operation(candidate, path, body, principal)
        except ApiError as error:
            status, payload = error.status, error.payload()
            candidate = copy.deepcopy(STATE)
        if status in (200, 201):
            candidate["highest_day"] = max(candidate["highest_day"], day)
            if candidate.get("format_version") == 4:
                event_day = body.get("since", day) if re.fullmatch(
                    r"/advisories/[^/]+/exploited", path) else day
                candidate["history_events"].append({
                    "sequence": len(candidate["history_events"]) + 1,
                    "request_day": day,
                    "event_day": event_day,
                    "path": path,
                    "body": copy.deepcopy(body),
                    "actor": actor,
                })
        candidate["idempotency"].setdefault(actor, {})[key] = {
            "request": fingerprint,
            "status": status,
            "body": payload,
        }
        self._commit(candidate)
        self._send(status, payload)

    def _cache_result(self, actor, key, fingerprint, status, payload):
        candidate = copy.deepcopy(STATE)
        candidate["idempotency"].setdefault(actor, {})[key] = {
            "request": fingerprint,
            "status": status,
            "body": payload,
        }
        self._commit(candidate)
        self._send(status, payload)

    def _commit(self, candidate):
        global STATE
        persist(candidate)
        STATE = candidate
        TIMELINE_CACHE.clear()

    def _test_endpoint(self, method, path):
        global STATE
        if path == "/_test/export" and method == "GET":
            self._send(200, {"format": "exposure-state-v1", "state": STATE})
            return
        if path == "/_test/reset" and method == "POST":
            body = self._read_json()
            state = initialize_stage4_state(validate_reset(body))
            self._commit(state)
            self._send(204)
            return
        if path == "/_test/import" and method == "POST":
            document = self._read_json()
            document = migrate_stage1_state(document)
            document = migrate_stage2_state(document)
            if (not isinstance(document, dict) or set(document) != {"format", "state"}
                    or document.get("format") != "exposure-state-v1"
                    or not valid_export_state(document.get("state"))):
                bad_request("The imported state document is invalid.")
            self._commit(initialize_stage4_state(document["state"]))
            self._send(204)
            return
        not_found()

    def _get(self, path, query, principal):
        if path == "/summary":
            params = parse_qs(query, keep_blank_values=True, strict_parsing=False)
            if set(params) - {"as_of", "known"} or any(len(values) != 1 for values in params.values()):
                bad_request()
            as_of = parse_as_of(params, STATE)
            known = parse_known(params, STATE, as_of)
            self._send(200, self._summary(as_of, known))
            return
        if path == "/exposures":
            self._list_exposures(query, principal)
            return
        match = re.fullmatch(r"/deployments/([^/]+)", path)
        if match:
            params = parse_qs(query, keep_blank_values=True, strict_parsing=False)
            if set(params) - {"as_of"} or any(len(values) != 1 for values in params.values()):
                bad_request()
            day = parse_as_of(params, STATE)
            deployment_id = match.group(1)
            view_state = timeline_state(STATE, STATE["highest_day"] if day is None else day)
            deployment = deployment_response(view_state["deployments"][deployment_id])
            self._send(200, {"deployment": deployment})
            return
        match = re.fullmatch(r"/advisories/([^/]+)", path)
        if match:
            advisory = STATE["advisories"][match.group(1)]
            self._send(200, {"advisory": advisory_response(advisory)})
            return
        not_found()

    def _send_html(self):
        try:
            with open(os.path.join(os.path.dirname(__file__), "dashboard.html"), "rb") as file:
                body = file.read()
        except OSError:
            self._send(500, {"error": {"code": "internal_error", "message": "Dashboard unavailable."}})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _summary(self, as_of=None, known=None):
        day = STATE["highest_day"] if as_of is None else as_of
        view_state = timeline_state(STATE, day, known)
        open_exposures = [
            one for one in view_state["exposures"]
            if one["opened_day"] <= day and (one["closed_day"] is None or one["closed_day"] > day)
        ]
        overdue = 0
        exploited = 0
        risk = 0
        for exposure in open_exposures:
            advisory = view_state["advisories"][exposure["advisory_id"]]
            deployment = view_state["deployments"][exposure["deployment_id"]]
            criticality, _ = current_settings(deployment, day)
            is_exploited = advisory["exploited_day"] is not None and advisory["exploited_day"] <= day
            due = fix_by_for(view_state, exposure, day)
            accepted = accepted_until(
                view_state, exposure["deployment_id"], exposure["advisory_id"], day)
            is_overdue = day > due and accepted is None
            overdue += int(is_overdue)
            exploited += int(is_exploited)
            if accepted is None:
                risk += (criticality * advisory["severity"] * (10 if is_exploited else 1)
                         * (5 if is_overdue else 1))
        return {
            "day": day,
            "open_exposures": len(open_exposures),
            "overdue": overdue,
            "exploited_open": exploited,
            "risk": risk,
        }

    def _list_exposures(self, query, principal):
        params = parse_qs(query, keep_blank_values=True, strict_parsing=False)
        if set(params) - {"deployment_id", "limit", "after", "ecosystem", "as_of", "known"}:
            bad_request()
        if any(len(values) != 1 for values in params.values()):
            bad_request()
        deployment_id = params.get("deployment_id", [None])[0]
        if deployment_id is not None:
            require_string(deployment_id, ID_RE)
            deployment = STATE["deployments"].get(deployment_id)
            if deployment is None or (principal["kind"] == "team" and deployment["team_id"] != principal["team_id"]):
                not_found()
        limit = 100
        if "limit" in params:
            raw_limit = params["limit"][0]
            if not re.fullmatch(r"[0-9]+", raw_limit):
                bad_request()
            limit = int(raw_limit)
            if not 1 <= limit <= 500:
                bad_request()
        after = params.get("after", [None])[0]
        after_key = None
        if after is not None:
            parts = after.split("/")
            if len(parts) != 2 or not all(ID_RE.fullmatch(part) for part in parts):
                bad_request()
            after_key = tuple(parts)
        ecosystem_filter = params.get("ecosystem", [None])[0]
        if ecosystem_filter is not None:
            ecosystem_filter = ecosystem_of(ecosystem_filter)
        as_of = parse_as_of(params, STATE)
        known = parse_known(params, STATE, as_of)
        view_day = STATE["highest_day"] if as_of is None else as_of
        view_state = timeline_state(STATE, view_day, known)
        selected = []
        for exposure in view_state["exposures"]:
            did = exposure["deployment_id"]
            if as_of is None:
                if exposure["closed_day"] is not None:
                    continue
            elif exposure["opened_day"] > as_of or (
                    exposure["closed_day"] is not None and exposure["closed_day"] <= as_of):
                continue
            if deployment_id is not None and did != deployment_id:
                continue
            if ecosystem_filter is not None and exposure["ecosystem"] != ecosystem_filter:
                continue
            if principal["kind"] == "team" and view_state["deployments"][did]["team_id"] != principal["team_id"]:
                continue
            key = (did, exposure["advisory_id"])
            if after_key is not None and key <= after_key:
                continue
            selected.append((key, exposure))
        selected.sort(key=lambda pair: pair[0])
        has_more = len(selected) > limit
        result = [get_exposure_view(view_state, exposure, as_of) for _, exposure in selected[:limit]]
        self._send(200, {"exposures": result, "has_more": has_more})

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_PUT(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()

    def do_PATCH(self):
        self._dispatch()


if __name__ == "__main__":
    STATE = initialize_stage4_state(load_state())
    if STATE["format_version"] == 4 and STATE["history_base"].get("format_version") == 3:
        persist(STATE)
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), ExposureHandler)
    server.daemon_threads = True
    server.serve_forever()
