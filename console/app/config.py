"""Settings from config.json and secrets from secret.json. Both are checked completely once at start."""
import json
import os
import re
import stat
from dataclasses import dataclass, field

CONFIG, SECRETS = "/config/config.json", "/config/secret.json"


@dataclass(frozen=True)
class Flag:
    key: str
    title: str
    risk: str
    allows: str


# The only place where flags are defined. Every flag is off by default; code asks settings.on("<key>").
FLAGS = (
    Flag("sql_read", "Read-only SQL", "medium", "Any SELECT the user has rights for, with a time and row limit"),
    Flag("sql_write", "Unrestricted SQL", "high", "Any statement the user has rights for, including DDL"),
    Flag("users", "Users and roles", "high", "Create, change and drop users, roles, grants, quotas, settings profiles and row policies"),
    Flag("operations", "Operations", "medium", "Stop queries and mutations, repair replication, control merges and fetches, OPTIMIZE, caches, reload"),
    Flag("tables", "Tables", "high", "Drop or empty tables, partitions, TTL, indexes, projections, comments"),
    Flag("backups", "Backups", "medium", "Start or cancel a backup, restore into a new database"),
    Flag("recovery", "Replica recovery", "high", "SYSTEM RESTORE REPLICA and SYSTEM DROP REPLICA. Wrong use loses replicas"),
)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    nodes: tuple
    port: int = 8123
    cluster: str = "ch_cluster"
    backup_collection: str = "backup_s3"
    title: str = "ClickHouse Console"
    allowed_hosts: tuple = ("localhost", "127.0.0.1")
    cookie_secure: bool = True
    trusted_proxies: tuple = ()
    listen_host: str = "0.0.0.0"
    listen_port: int = 8080
    tls_cert: str = ""
    tls_key: str = ""
    session_idle: int = 30          # minutes
    session_max: int = 8            # hours
    max_sessions: int = 200
    concurrent_queries: int = 6
    panel_max_seconds: int = 10
    panel_max_threads: int = 2
    panel_max_memory_mb: int = 512
    cache_mb: int = 16
    sql_max_seconds: int = 60
    sql_max_rows: int = 1000
    sql_max_threads: int = 4
    sql_max_memory_mb: int = 4096
    csv_max_rows: int = 100000
    max_response_mb: int = 20
    change_max_seconds: int = 600
    read_only: bool = False
    flags: frozenset = field(default_factory=frozenset)
    monitor_user: str = ""
    monitor_password: str = field(default="", repr=False)
    tls_key_password: str = field(default="", repr=False)

    def on(self, key):
        """read_only is the emergency switch: it wins over every flag that changes something."""
        return key in self.flags and (not self.read_only or key == "sql_read")


# section -> key -> (attribute, type, lowest, highest)
KEYS = {
    "clickhouse": {"nodes": ("nodes", list, 1, 100), "http_port": ("port", int, 1, 65535), "cluster": ("cluster", str), "backup_collection": ("backup_collection", str)},
    "web": {"title": ("title", str), "allowed_hosts": ("allowed_hosts", list, 1, 50), "cookie_secure": ("cookie_secure", bool), "trusted_proxies": ("trusted_proxies", list, 0, 50),
            "listen_host": ("listen_host", str), "listen_port": ("listen_port", int, 1, 65535), "tls_cert": ("tls_cert", str), "tls_key": ("tls_key", str),
            "session_idle_minutes": ("session_idle", int, 1, 1440), "session_max_hours": ("session_max", int, 1, 168), "max_sessions": ("max_sessions", int, 1, 1000)},
    "limits": {"concurrent_queries": ("concurrent_queries", int, 1, 50), "panel_max_seconds": ("panel_max_seconds", int, 1, 60), "panel_max_threads": ("panel_max_threads", int, 1, 4),
               "panel_max_memory_mb": ("panel_max_memory_mb", int, 64, 4096), "cache_mb": ("cache_mb", int, 1, 64), "sql_max_seconds": ("sql_max_seconds", int, 1, 3600),
               "sql_max_threads": ("sql_max_threads", int, 1, 128), "sql_max_memory_mb": ("sql_max_memory_mb", int, 64, 10**6), "sql_max_rows": ("sql_max_rows", int, 1, 10000), "csv_max_rows": ("csv_max_rows", int, 1, 10**7), "max_response_mb": ("max_response_mb", int, 1, 200),
               "change_max_seconds": ("change_max_seconds", int, 10, 86400)},
}
SECRET_KEYS = {"monitor_user": str, "monitor_password": str, "tls_key_password": str}
NAMES = {str: "text", int: "a whole number", bool: "true or false", list: "a list of text", dict: "an object"}


def _read(path, what):
    def pairs(items):
        out = {}
        for k, v in items:
            if k in out:
                raise ConfigError("%s: the key %s is there twice" % (path, k))
            out[k] = v
        return out
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f, object_pairs_hook=pairs)
    except FileNotFoundError:
        raise ConfigError("%s not found: %s. Copy %s.example" % (what, path, what)) from None
    except PermissionError:
        raise ConfigError("%s is not readable for UID %d. See README: Files and rights" % (path, os.getuid())) from None
    except (json.JSONDecodeError, UnicodeDecodeError) as e:       # the position only, never the content
        raise ConfigError("%s is not valid JSON%s" % (path, " (line %d, column %d)" % (e.lineno, e.colno) if isinstance(e, json.JSONDecodeError) else "")) from None
    except OSError as e:
        raise ConfigError("%s cannot be read: %s" % (path, e.strerror)) from None
    if not isinstance(data, dict):
        raise ConfigError("%s must contain one JSON object" % path)
    return data


def _check(name, value, kind, low=None, high=None):
    if type(value) is not kind or kind is list and any(type(v) is not str or not v.strip() for v in value):
        raise ConfigError("%s must be %s" % (name, NAMES[kind]))
    size = len(value) if kind is list else value
    if low is not None and not low <= size <= high:
        raise ConfigError("%s must %s between %d and %d" % (name, "have" if kind is list else "be", low, high) + (" entries" if kind is list else ""))
    return tuple(v.strip() for v in value) if kind is list else value


def _unknown(path, name, key, known):
    if key in SECRET_KEYS or re.search(r"passw|secret|token|private", key, re.I):
        raise ConfigError("%s: %s is a secret or looks like one. Secrets belong in secret.json (%s)" % (path, name, ", ".join(SECRET_KEYS)))
    raise ConfigError("%s: unknown key %s. Known: %s" % (path, name, ", ".join(known)))


def load(config=CONFIG, secret=SECRETS, secret_needed=False):
    data, values = _read(config, "config.json"), {}
    for section, content in data.items():
        if section == "read_only":
            values["read_only"] = _check("read_only", content, bool)
            continue
        if section not in KEYS and section != "features":
            _unknown(config, section, section, [*KEYS, "features", "read_only"])
        _check(section, content, dict)
        if section == "features":
            known = [f.key for f in FLAGS]
            for key in content:
                if key not in known:        # a typing error must not silently leave a feature in the wrong state
                    _unknown(config, "features." + key, key, known)
            values["flags"] = frozenset(k for k, v in content.items() if _check("features." + k, v, bool))
            continue
        for key, value in content.items():
            if key not in KEYS[section]:
                _unknown(config, section + "." + key, key, KEYS[section])
            attribute, *rule = KEYS[section][key]
            values[attribute] = _check(section + "." + key, value, *rule)
    values.update(load_secrets(secret, secret_needed))
    if "nodes" not in values:
        raise ConfigError('clickhouse.nodes is missing, example: ["10.0.0.11", "10.0.0.12", "10.0.0.13"]')
    s = Settings(**values)
    if any(not re.fullmatch(r"[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\]", n) for n in s.nodes) or len(set(s.nodes)) != len(s.nodes):
        raise ConfigError("clickhouse.nodes must be different addresses without scheme and port")
    if "*" in s.allowed_hosts:
        raise ConfigError("web.allowed_hosts must name the hosts. * would switch the check off")
    if "*" in s.trusted_proxies:
        raise ConfigError("web.trusted_proxies must name the proxies. * would let everybody invent an address")
    if bool(s.tls_cert) != bool(s.tls_key):
        raise ConfigError("web.tls_cert and web.tls_key belong together: set both or none")
    if not s.cluster or not s.backup_collection:
        raise ConfigError("clickhouse.cluster and clickhouse.backup_collection must not be empty")
    return s


def load_secrets(path, needed):
    if not needed and not os.path.lexists(path):
        return {}
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError as e:
        raise ConfigError("secret.json cannot be read: %s: %s" % (path, e.strerror)) from None
    if mode & 0o007:
        raise ConfigError("%s has mode %03o: everybody on the machine can open it. Use 400, see README: Files and rights" % (path, mode))
    data = _read(path, "secret.json")
    for key, value in data.items():
        if key not in SECRET_KEYS:
            raise ConfigError("%s: unknown key %s. Known: %s" % (path, key, ", ".join(SECRET_KEYS)))
        _check("secret.json: " + key, value, str)
    if bool(data.get("monitor_user")) != bool(data.get("monitor_password")):
        raise ConfigError("%s: monitor_user and monitor_password belong together: set both or none" % path)
    return data
