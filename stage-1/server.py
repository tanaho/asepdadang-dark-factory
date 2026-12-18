import copy
import json
import os
import re
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


VERSION_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\Z")
PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
STATE_PATH = os.environ.get("STATE_PATH", "/data/state.json")
STATE_LOCK = threading.RLock()
STATE = None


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
        "format_version": 1,
        "teams": {},
        "deployments": {},
        "tokens": {},
        "used_tokens": [],
        "token_history": [],
        "releases": {},
        "advisories": {},
        "scans": [],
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


def parse_version(value):
    if not isinstance(value, str):
        bad_request()
    match = VERSION_RE.fullmatch(value)
    if match is None:
        bad_request()
    return tuple(int(component) for component in match.groups())


def validate_ranges(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 10:
        bad_request()
    ranges = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"introduced", "fixed"}:
            bad_request()
        introduced = item["introduced"]
        fixed = item["fixed"]
        introduced_key = None if introduced is None else parse_version(introduced)
        fixed_key = None if fixed is None else parse_version(fixed)
        if introduced_key is not None and fixed_key is not None and introduced_key >= fixed_key:
            bad_request()
        ranges.append({"introduced": introduced, "fixed": fixed})
    return ranges


def version_in_ranges(version, ranges):
    version_key = parse_version(version)
    for one in ranges:
        introduced = None if one["introduced"] is None else parse_version(one["introduced"])
        fixed = None if one["fixed"] is None else parse_version(one["fixed"])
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
            "packages": {},
            "last_scan_day": None,
            "changes": [],
        }
    return state


def valid_export_state(document):
    if not isinstance(document, dict):
        return False
    expected = {
        "format_version", "teams", "deployments", "tokens", "used_tokens", "token_history",
        "releases", "advisories", "scans", "exposures", "plans", "idempotency", "highest_day",
    }
    if (set(document) != expected or not is_int(document.get("format_version"))
            or document.get("format_version") != 1):
        return False
    if not all(isinstance(document.get(key), dict) for key in
               ("teams", "deployments", "tokens", "releases", "advisories", "plans", "idempotency")):
        return False
    if not isinstance(document.get("used_tokens"), list) or not all(
        isinstance(token, str) and token for token in document["used_tokens"]
    ):
        return False
    if (len(set(document["used_tokens"])) != len(document["used_tokens"])
            or not is_int(document.get("highest_day")) or document["highest_day"] < 0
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
                "last_scan_day", "changes",
            })
            if deployment["deployment_id"] != deployment_id or deployment["team_id"] not in teams:
                return False
            require_integer(deployment["criticality"], 1, 5)
            validate_windows(deployment["windows"])
            if not isinstance(deployment["packages"], dict):
                return False
            for package, version in deployment["packages"].items():
                require_string(package, PACKAGE_RE)
                parse_version(version)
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
            require_string(package, PACKAGE_RE)
            if not isinstance(versions, dict):
                return False
            for version, release_day in versions.items():
                parse_version(version)
                require_integer(release_day, 0)
                if release_day > document["highest_day"]:
                    return False

        advisories = document["advisories"]
        for advisory_id, advisory in advisories.items():
            require_string(advisory_id, ID_RE)
            require_object(advisory, {
                "advisory_id", "package", "ranges", "severity", "likelihood",
                "published_day", "exploited_day",
            })
            if advisory["advisory_id"] != advisory_id:
                return False
            require_string(advisory["package"], PACKAGE_RE)
            validate_ranges(advisory["ranges"])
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
                require_object(package, {"package", "version"})
                require_string(package["package"], PACKAGE_RE)
                parse_version(package["version"])
                if package["version"] not in releases.get(package["package"], {}):
                    return False
                if package["package"] in packages_seen:
                    return False
                packages_seen.add(package["package"])

        active = set()
        for exposure in document["exposures"]:
            require_object(exposure, {
                "deployment_id", "advisory_id", "package", "version",
                "opened_day", "fix_by", "closed_day",
            })
            did, aid = exposure["deployment_id"], exposure["advisory_id"]
            if did not in deployments or aid not in advisories:
                return False
            if exposure["package"] != advisories[aid]["package"]:
                return False
            parse_version(exposure["version"])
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
            if len(plan["upgrades"]) > plan["slots"]:
                return False
            for upgrade in plan["upgrades"]:
                require_object(upgrade, {"deployment_id", "package", "version"})
                did, package = upgrade["deployment_id"], upgrade["package"]
                if did not in deployments:
                    return False
                require_string(package, PACKAGE_RE)
                parse_version(upgrade["version"])
                if upgrade["version"] not in releases.get(package, {}):
                    return False
                if releases[package][upgrade["version"]] > plan["day"]:
                    return False
                if (did, package) in pairs:
                    return False
                pairs.add((did, package))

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
    token = authorization.strip().split()[-1] if authorization.strip() else ""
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
    if method == "POST" and re.fullmatch(r"/advisories/[^/]+/exploited", path):
        return kind == "feed"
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
    match = re.fullmatch(r"/advisories/([^/]+)(?:/exploited)?", path)
    if match:
        advisory_id = match.group(1)
        require_string(advisory_id, ID_RE)
        if advisory_id not in state["advisories"]:
            not_found()


def current_settings(deployment, day):
    criticality = deployment["criticality"]
    windows = deployment["windows"]
    for change in deployment["changes"]:
        if change["day"] <= day:
            if "criticality" in change:
                criticality = change["criticality"]
            if "windows" in change:
                windows = change["windows"]
    return criticality, windows


def deployment_response(deployment):
    return {
        "deployment_id": deployment["deployment_id"],
        "team_id": deployment["team_id"],
        "criticality": deployment["criticality"],
        "windows": list(deployment["windows"]),
        "packages": [
            {"package": package, "version": version}
            for package, version in sorted(deployment["packages"].items())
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
    return advisory["package"] and version_in_ranges(version, advisory["ranges"])


def open_exposure(state, deployment_id, advisory, version, day):
    fix_days = 7 if advisory["severity"] >= 90 else 30 if advisory["severity"] >= 70 else 90 if advisory["severity"] >= 40 else 180
    state["exposures"].append({
        "deployment_id": deployment_id,
        "advisory_id": advisory["advisory_id"],
        "package": advisory["package"],
        "version": version,
        "opened_day": day,
        "fix_by": day + fix_days,
        "closed_day": None,
    })


def reconcile_deployment(state, deployment, day):
    did = deployment["deployment_id"]
    for advisory in state["advisories"].values():
        version = deployment["packages"].get(advisory["package"])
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
        "package": advisory["package"],
        "ranges": copy.deepcopy(advisory["ranges"]),
        "severity": advisory["severity"],
        "likelihood": advisory["likelihood"],
        "published_day": advisory["published_day"],
        "exploited_day": advisory["exploited_day"],
    }


def validate_body_for_path(path, body):
    if not isinstance(body, dict):
        bad_request()
    if path == "/releases":
        require_object(body, {"package", "version", "day"})
        require_string(body["package"], PACKAGE_RE)
        parse_version(body["version"])
        require_integer(body["day"], 0)
    elif path == "/advisories":
        require_object(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
        require_string(body["advisory_id"], ID_RE)
        require_string(body["package"], PACKAGE_RE)
        validate_ranges(body["ranges"])
        require_integer(body["severity"], 0, 100)
        require_integer(body["likelihood"], 0, 1000)
        require_integer(body["day"], 0)
    elif re.fullmatch(r"/advisories/[^/]+/exploited", path):
        require_object(body, {"day"})
        require_integer(body["day"], 0)
    elif re.fullmatch(r"/deployments/[^/]+/scans", path):
        require_object(body, {"day", "packages"})
        require_integer(body["day"], 0)
        if not isinstance(body["packages"], list):
            bad_request()
        seen = set()
        for item in body["packages"]:
            require_object(item, {"package", "version"})
            require_string(item["package"], PACKAGE_RE)
            parse_version(item["version"])
            if item["package"] in seen:
                bad_request()
            seen.add(item["package"])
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


def get_exposure_view(state, exposure):
    advisory = state["advisories"][exposure["advisory_id"]]
    return {
        "deployment_id": exposure["deployment_id"],
        "advisory_id": exposure["advisory_id"],
        "package": exposure["package"],
        "version": exposure["version"],
        "opened_day": exposure["opened_day"],
        "fix_by": exposure["fix_by"],
        "exploited": advisory["exploited_day"] is not None,
        "overdue": state["highest_day"] > exposure["fix_by"],
    }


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
        advisory = state["advisories"][exposure["advisory_id"]]
        exploited = advisory["exploited_day"] is not None and advisory["exploited_day"] <= day
        weight = criticality * advisory["severity"] * (10 if exploited else 1)
        if day > exposure["fix_by"]:
            weight *= 5
        ranked.append(((-weight, exposure["deployment_id"], exposure["advisory_id"]), exposure))
    ranked.sort(key=lambda pair: pair[0])
    upgrades = []
    selected = set()
    for _, exposure in ranked:
        if len(upgrades) >= slots:
            break
        deployment_id = exposure["deployment_id"]
        package = exposure["package"]
        pair = (deployment_id, package)
        if pair in selected:
            continue
        deployment = state["deployments"][deployment_id]
        current = deployment["packages"].get(package)
        if current is None:
            continue
        current_key = parse_version(current)
        released = [
            version for version, release_day in state["releases"].get(package, {}).items()
            if release_day <= day and parse_version(version) > current_key
        ]
        released.sort(key=parse_version)
        advisory = state["advisories"][exposure["advisory_id"]]
        target = next((version for version in released
                       if not version_in_ranges(version, advisory["ranges"])), None)
        if target is None:
            continue
        upgrades.append({"deployment_id": deployment_id, "package": package, "version": target})
        selected.add(pair)
    plan = {"day": day, "slots": slots, "upgrades": upgrades}
    state["plans"][str(day)] = copy.deepcopy(plan)
    return 201, {"plan": plan}


def perform_operation(state, path, body):
    day = body["day"]
    if path == "/releases":
        package, version = body["package"], body["version"]
        versions = state["releases"].setdefault(package, {})
        if version in versions:
            raise ApiError(409, "already_released", "That package version has already been released.")
        versions[version] = day
        return 201, {"release": {"package": package, "version": version, "day": day}}
    if path == "/advisories":
        advisory_id = body["advisory_id"]
        if advisory_id in state["advisories"]:
            raise ApiError(409, "already_exists", "That advisory already exists.")
        advisory = {
            "advisory_id": advisory_id,
            "package": body["package"],
            "ranges": copy.deepcopy(body["ranges"]),
            "severity": body["severity"],
            "likelihood": body["likelihood"],
            "published_day": day,
            "exploited_day": None,
        }
        state["advisories"][advisory_id] = advisory
        for deployment in state["deployments"].values():
            version = deployment["packages"].get(advisory["package"])
            if version is not None and exposure_applies(version, advisory):
                open_exposure(state, deployment["deployment_id"], advisory, version, day)
        return 201, {"advisory": advisory_response(advisory)}
    match = re.fullmatch(r"/advisories/([^/]+)/exploited", path)
    if match:
        advisory = state["advisories"][match.group(1)]
        if advisory["exploited_day"] is not None:
            raise ApiError(409, "already_exploited", "That advisory is already flagged as exploited.")
        advisory["exploited_day"] = day
        return 200, {"advisory": advisory_response(advisory)}
    match = re.fullmatch(r"/deployments/([^/]+)/scans", path)
    if match:
        deployment = state["deployments"][match.group(1)]
        packages = {}
        for item in body["packages"]:
            if item["version"] not in state["releases"].get(item["package"], {}):
                raise ApiError(409, "unknown_release", "The package version has not been released.")
            packages[item["package"]] = item["version"]
        deployment["packages"] = packages
        deployment["last_scan_day"] = day
        state["scans"].append({
            "deployment_id": deployment["deployment_id"],
            "day": day,
            "packages": [
                {"package": package, "version": version}
                for package, version in sorted(packages.items())
            ],
        })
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
    bad_request()


def error_response(error):
    if isinstance(error, ApiError):
        return error.status, error.payload()
    return 500, {"error": {"code": "internal_error", "message": "The request could not be completed."}}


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
                validate_body_for_path(path, body)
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
        if day < STATE["highest_day"]:
            self._cache_result(actor, key, fingerprint, 409, {
                "error": {"code": "stale_time", "message": "The request day is older than the latest accepted day."}
            })
            return
        candidate = copy.deepcopy(STATE)
        try:
            status, payload = perform_operation(candidate, path, body)
        except ApiError as error:
            status, payload = error.status, error.payload()
            candidate = copy.deepcopy(STATE)
        if status in (200, 201):
            candidate["highest_day"] = max(candidate["highest_day"], day)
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

    def _test_endpoint(self, method, path):
        global STATE
        if path == "/_test/export" and method == "GET":
            self._send(200, {"format": "exposure-state-v1", "state": STATE})
            return
        if path == "/_test/reset" and method == "POST":
            body = self._read_json()
            state = validate_reset(body)
            self._commit(state)
            self._send(204)
            return
        if path == "/_test/import" and method == "POST":
            document = self._read_json()
            if (not isinstance(document, dict) or set(document) != {"format", "state"}
                    or document.get("format") != "exposure-state-v1"
                    or not valid_export_state(document.get("state"))):
                bad_request("The imported state document is invalid.")
            self._commit(document["state"])
            self._send(204)
            return
        not_found()

    def _get(self, path, query, principal):
        if path == "/summary":
            self._send(200, self._summary())
            return
        if path == "/exposures":
            self._list_exposures(query, principal)
            return
        match = re.fullmatch(r"/deployments/([^/]+)", path)
        if match:
            self._send(200, {"deployment": deployment_response(STATE["deployments"][match.group(1)])})
            return
        match = re.fullmatch(r"/advisories/([^/]+)", path)
        if match:
            advisory = STATE["advisories"][match.group(1)]
            self._send(200, {"advisory": advisory_response(advisory)})
            return
        not_found()

    def _summary(self):
        open_exposures = [one for one in STATE["exposures"] if one["closed_day"] is None]
        day = STATE["highest_day"]
        overdue = 0
        exploited = 0
        risk = 0
        for exposure in open_exposures:
            advisory = STATE["advisories"][exposure["advisory_id"]]
            deployment = STATE["deployments"][exposure["deployment_id"]]
            criticality, _ = current_settings(deployment, day)
            is_exploited = advisory["exploited_day"] is not None
            is_overdue = day > exposure["fix_by"]
            overdue += int(is_overdue)
            exploited += int(is_exploited)
            risk += criticality * advisory["severity"] * (10 if is_exploited else 1) * (5 if is_overdue else 1)
        return {
            "day": day,
            "open_exposures": len(open_exposures),
            "overdue": overdue,
            "exploited_open": exploited,
            "risk": risk,
        }

    def _list_exposures(self, query, principal):
        params = parse_qs(query, keep_blank_values=True, strict_parsing=False)
        if set(params) - {"deployment_id", "limit", "after"}:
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
        selected = []
        for exposure in STATE["exposures"]:
            did = exposure["deployment_id"]
            if exposure["closed_day"] is not None:
                continue
            if deployment_id is not None and did != deployment_id:
                continue
            if principal["kind"] == "team" and STATE["deployments"][did]["team_id"] != principal["team_id"]:
                continue
            key = (did, exposure["advisory_id"])
            if after_key is not None and key <= after_key:
                continue
            selected.append((key, exposure))
        selected.sort(key=lambda pair: pair[0])
        has_more = len(selected) > limit
        result = [get_exposure_view(STATE, exposure) for _, exposure in selected[:limit]]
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
    STATE = load_state()
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), ExposureHandler)
    server.daemon_threads = True
    server.serve_forever()
