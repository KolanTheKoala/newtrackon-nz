import hashlib
import pprint
import random
import socket
import string
import struct
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from logging import getLogger
from os import urandom
import threading
from ipaddress import ip_address as _ip_addr
from time import time
from typing import NamedTuple, TypedDict, cast
from urllib.parse import ParseResult, urlencode, urlparse

import requests
import urllib3.util.connection as _u3c
from dns import resolver
from dns.exception import DNSException
from dns.rdata import Rdata
from urllib3.exceptions import HTTPError
from urllib3.response import HTTPResponse

from newtrackon.bdecode import BDecodedValue, bdecode
from newtrackon.persistence import HistoryData, submitted_data
from newtrackon.utils import ProtocolPref, build_httpx_url, process_txt_prefs

# Round-trip time of the last successful UDP announce, per thread (connect request -> reply only,
# so DNS lookups and retry timeouts are not counted as latency).
rtt = threading.local()

# Socket address types for getaddrinfo results
SockAddr = tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes]
AddrInfo = tuple[socket.AddressFamily, socket.SocketKind, int, str, SockAddr]


class ScraperResult(NamedTuple):
    """Result from a successful tracker scrape attempt."""

    interval: int
    url: str
    latency: int


class AttemptResult(NamedTuple):
    """Result from an individual protocol attempt (HTTP/UDP)."""

    status: int
    interval: int | None
    url: str
    latency: int


HTTP_PORT: int = 6881
UDP_PORT: int = 30461
MAX_PEERS = 10  # a random info hash has no real swarm; anything beyond noise is a tracker injecting fake peers
PEER_ID_PREFIX = "-qB5230-"
# What our test clients look like: each check picks one of these real clients (matching peer ID and User-Agent) and a
# random port, so a tracker can't easily pick our checks out and treat them better than real users.
CLIENT_PROFILES = (("-qB5120-", "qBittorrent/5.1.2"), ("-qB5050-", "qBittorrent/5.0.5"), ("-qB5030-", "qBittorrent/5.0.3"),
                   ("-qB4670-", "qBittorrent/4.6.7"), ("-TR4060-", "Transmission/4.0.6"), ("-TR4050-", "Transmission/4.0.5"))
PROBE_PORTS = (20000, 59990)  # client A's port is an even number in this range; B uses +1, the connection-ID test +2
PEER_ID_CHARS = string.ascii_letters + string.digits + "-_.~"
my_ipv4: str | None = None
my_ipv6: str | None = None
SCRAPING_HEADERS: dict[str, str] = {
    "User-Agent": "qBittorrent/4.3.9",
    "Accept-Encoding": "gzip",
    "Connection": "close",
}
MAX_RESPONSE_SIZE: int = 1024 * 1024  # 1MB

logger = getLogger("newtrackon")


# ---- probes only ever connect to public addresses ----
# update_ips() rejects trackers whose name points at a private address, but the name is resolved again when a
# probe connects; a name that changes its answer in between (DNS rebinding) could otherwise aim a probe at this
# server's own services. So the address actually connected to is checked too: in urllib3 for HTTP(S), and right
# before connect() for UDP. (Deliberate non-tracker targets, like the tunnel gateway RTT query, don't use these.)
def ip_is_public(ip: object) -> bool:
    """Globally routable unicast address (same rule as update_ips); IPv4-mapped IPv6 is judged as IPv4."""
    try:
        a = _ip_addr(str(ip).split("%")[0])
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_global and not a.is_reserved and not a.is_multicast and not (a.version == 6 and a.is_site_local)


def require_public(sa: object) -> None:
    """Raise OSError (as a failed connect would) unless sockaddr sa points at a public address."""
    ip = sa[0] if isinstance(sa, tuple) else sa
    if not ip_is_public(ip):
        raise OSError(f"refusing to connect to non-public address {ip}")


_u3c_create_connection = _u3c.create_connection


_conn = threading.local()  # per thread: .track (record per-address results), .pin (use only this address), .last (connected to)


def _public_create_connection(address, *args, **kwargs):  # type: ignore[no-untyped-def]
    """urllib3 connect: resolve, keep public addresses only, connect by address (TLS still checks the hostname).
    Every public address is tried in turn, known-good first; during a tracker check each result is recorded."""
    host, port = address
    infos = socket.getaddrinfo(host, port, _u3c.allowed_gai_family(), socket.SOCK_STREAM)
    public = []
    for i in infos:
        if ip_is_public(i[4][0]) and all(i[4][0] != p[4][0] for p in public):
            public.append(i)
    if not public:
        raise OSError(f"refusing to connect to {host}: no public address")
    track = getattr(_conn, "track", False)
    pin = getattr(_conn, "pin", None)
    if pin:
        public = [i for i in public if i[4][0] == pin] or public[:0]
        if not public:
            raise OSError(f"{pin} is no longer published for {host}")
    public.sort(key=lambda i: _addr_rank(host, port, i[4][0]))
    published = {i[4][0] for i in infos}
    err: OSError | None = None
    for info in public:
        ip = info[4][0]
        try:
            sock = _u3c_create_connection((ip, port), *args, **kwargs)
        except OSError as e:
            err = e
            if track:
                addr_record(host, port, ip, False, published)
            continue
        _conn.last = (host, port, ip)
        return sock
    assert err is not None
    raise err


_u3c.create_connection = _public_create_connection

to_redact: list[str] = [str(HTTP_PORT), str(UDP_PORT)]


class PeerInfo(TypedDict):
    IP: str
    port: int


HTTPAnnounceResponse = dict[str, BDecodedValue | str | list[PeerInfo]]


class UDPAnnounceResponse(TypedDict):
    interval: int
    leechers: int
    seeds: int
    peers: list[PeerInfo]


def attempt_submitted(url: str) -> ScraperResult:
    submitted_url = urlparse(url)
    try:
        failover_ip: str = str(socket.getaddrinfo(submitted_url.hostname, None)[0][4][0])
    except OSError:
        failover_ip = ""

    valid_bep_34, bep_34_info = get_bep_34(submitted_url.hostname)

    if valid_bep_34:  # Hostname has a valid TXT record as per BEP34
        if not bep_34_info:
            logger.info(
                "Hostname denies connection via BEP34, giving up on submitted tracker %s",
                url,
            )
            submitted_data.appendleft(
                {
                    "url": url,
                    "time": int(time()),
                    "status": 0,
                    "ip": failover_ip,
                    "info": ["Host denied connection according to BEP34"],
                }
            )
            raise RuntimeError
        logger.info(
            "Tracker %s sets protocol and port preferences from BEP34: %s",
            url,
            bep_34_info,
        )
        return attempt_from_txt_prefs(submitted_url, failover_ip, bep_34_info)
    # No valid BEP34, attempting all protocols
    return attempt_all_protocols(submitted_url, failover_ip)


def attempt_from_txt_prefs(submitted_url: ParseResult, failover_ip: str, txt_prefs: list[ProtocolPref]) -> ScraperResult:
    for protocol, port in txt_prefs:
        preferred_url = submitted_url._replace(netloc=f"{submitted_url.hostname}:{port}")
        if protocol == "udp":
            result = attempt_udp(failover_ip, preferred_url.netloc)
            if result.status and result.interval is not None:
                return ScraperResult(result.interval, result.url, result.latency)
        elif protocol == "tcp":
            http_result = attempt_https_http(failover_ip, preferred_url)
            if http_result is not None:
                return ScraperResult(http_result.interval, http_result.url, http_result.latency)

    logger.info(
        "All DNS TXT protocol preferences failed, giving up on submitted tracker %s",
        submitted_url.geturl(),
    )
    raise RuntimeError


def attempt_all_protocols(submitted_url: ParseResult, failover_ip: str) -> ScraperResult:
    # UDP scrape
    if submitted_url.port:  # If the tracker netloc has a port, try with UDP
        result = attempt_udp(failover_ip, submitted_url.netloc)
        if result.status and result.interval is not None:
            return ScraperResult(result.interval, result.url, result.latency)

        logger.info("%s UDP failed", result.url)

    # HTTPS and HTTP scrape
    http_result = attempt_https_http(failover_ip, submitted_url)
    if http_result is not None:
        return ScraperResult(http_result.interval, http_result.url, http_result.latency)
    logger.info(
        "All protocols failed, giving up on submitted tracker %s",
        submitted_url.geturl(),
    )
    raise RuntimeError


def attempt_https_http(failover_ip: str, url: ParseResult, log_to_submitted: bool = True) -> ScraperResult | None:
    # HTTP scrape first (plain HTTP preferred over HTTPS)
    http_result = attempt_httpx(failover_ip, url, tls=False, log_to_submitted=log_to_submitted)
    if http_result.status and http_result.interval is not None:
        return ScraperResult(http_result.interval, http_result.url, http_result.latency)

    logger.info("%s HTTP failed", http_result.url)

    # HTTPS scrape as last resort
    https_result = attempt_httpx(failover_ip, url, tls=True, log_to_submitted=log_to_submitted)
    if https_result.status and https_result.interval is not None:
        return ScraperResult(https_result.interval, https_result.url, https_result.latency)

    logger.info("%s HTTPS failed", https_result.url)
    return None


def attempt_httpx(failover_ip: str, submitted_url: ParseResult, tls: bool = True, log_to_submitted: bool = True) -> AttemptResult:
    http_url = build_httpx_url(submitted_url, tls)
    pp = pprint.PrettyPrinter(width=999999, compact=True)
    t1 = time()
    latency = 0
    status = 0
    interval: int | None = None
    info: list[str] = []
    try:
        http_response = announce_http(http_url)
        latency = int((time() - t1) * 1000)
        pretty_data = redact_origin(pp.pformat(http_response))
        info = [pretty_data]
        status = 1
        raw_interval = http_response.get("interval")
        if isinstance(raw_interval, int):
            interval = raw_interval
    except RuntimeError as e:
        info = [redact_origin(str(e))]
        status = 0
    if log_to_submitted:
        debug_http: HistoryData = {"url": http_url, "time": int(t1), "ip": failover_ip, "info": info, "status": status}
        submitted_data.appendleft(debug_http)
    return AttemptResult(status, interval, http_url, latency)


def attempt_udp(failover_ip: str, tracker_netloc: str) -> AttemptResult:
    pp = pprint.PrettyPrinter(width=999999, compact=True)
    udp_url = "udp://" + tracker_netloc + "/announce"
    t1 = time()
    latency = 0
    status = 0
    interval: int | None = None
    info: list[str] = []
    ip = failover_ip
    try:
        parsed_response, resolved_ip = announce_udp(udp_url)
        latency = int((time() - t1) * 1000)
        pretty_data = redact_origin(pp.pformat(parsed_response))
        info = [pretty_data]
        status = 1
        interval = parsed_response["interval"]
        if resolved_ip is not None:
            ip = resolved_ip
    except RuntimeError as e:
        error_msg = str(e)
        info = [error_msg]
        status = 0
        if error_msg == "Can't resolve IP":
            ip = ""
    udp_attempt_result: HistoryData = {"url": udp_url, "time": int(t1), "ip": ip, "info": info, "status": status}
    submitted_data.appendleft(udp_attempt_result)
    return AttemptResult(status, interval, udp_url, latency)


def get_bep_34(hostname: str | None) -> tuple[bool, list[ProtocolPref] | None]:
    """Querying for http://bittorrent.org/beps/bep_0034.html"""
    if hostname is None:
        return False, None
    try:
        answer: resolver.Answer = resolver.resolve(hostname, "TXT")
        for rdata in cast(Iterable[Rdata], answer):
            record_text = str(rdata).strip('"')
            if record_text.startswith("BITTORRENT"):
                return True, process_txt_prefs(record_text)
    except DNSException:
        pass
    return False, None


def new_client() -> None:
    """Start a check as a fresh client: a random real-client profile and a random port, for this thread."""
    rtt.profile = random.choice(CLIENT_PROFILES)
    rtt.probe_port = random.randrange(PROBE_PORTS[0], PROBE_PORTS[1], 2)


def probe_port(default: int) -> int:
    return getattr(rtt, "probe_port", None) or default


def headers() -> dict[str, str]:
    """SCRAPING_HEADERS with the current client's User-Agent."""
    prof = getattr(rtt, "profile", None)
    return {**SCRAPING_HEADERS, "User-Agent": prof[1]} if prof else SCRAPING_HEADERS


def generate_peer_id() -> bytes:
    prof = getattr(rtt, "profile", None)
    return ((prof[0] if prof else PEER_ID_PREFIX) + "".join(random.choices(PEER_ID_CHARS, k=12))).encode()


def test_info_hash() -> bytes:
    """A random info hash for a test announce, never containing byte 0x26 ('&'). Some trackers (retracker.x2k.ru,
    tr2.trkb.ru) percent-decode the query string before splitting it on '&', so a hash holding that byte (7.5% of
    random ones) reaches them cut short and is refused as "Invalid info_hash": a false Down, not a fault we can see."""
    while True:
        h = urandom(20)
        if 0x26 not in h:
            return h


NUMWANT = {"-qB": 200, "-TR": 80}  # peers each client asks for (qBittorrent/libtorrent 200, Transmission 80)


def numwant(peer_id: bytes, stopping: bool = False) -> int:
    """How many peers this client asks for: what the real client sends (0 when it's leaving the swarm)."""
    pid = peer_id if isinstance(peer_id, bytes) else str(peer_id).encode()
    return 0 if stopping else next((n for p, n in NUMWANT.items() if pid.startswith(p.encode())), 50)


def client_args(peer_id: bytes, event: str | None = None) -> dict[str, object]:
    """The fields real clients send with every HTTP announce besides the basics: numwant, and their key (the same for all
    of one client's announces). Without numwant a tracker may hand out no peers at all, which real clients never see."""
    pid = peer_id if isinstance(peer_id, bytes) else str(peer_id).encode()
    return {"numwant": numwant(pid, event == "stopped"), "key": hashlib.sha1(pid).hexdigest()[:8].upper()}


def parse_http_tracker_response(data: bytes) -> HTTPAnnounceResponse:
    """Decode and interpret a bencoded HTTP tracker response."""
    bdecoded_response = bdecode(data)
    response: HTTPAnnounceResponse = {}
    if not isinstance(bdecoded_response, dict):
        raise TypeError("Could not extract the bencoded dict, probably invalid format")
    for key, value in bdecoded_response.items():
        response[key.decode()] = value

    for key, ip_family in (("peers", socket.AF_INET), ("peers6", socket.AF_INET6)):
        if key not in response:
            continue
        peers = response[key]
        if isinstance(peers, bytes):
            response[key] = decode_binary_peers_list(peers, 0, ip_family)
        elif not isinstance(peers, list):
            raise RuntimeError(f"Invalid peer list for '{key}': expected a list, got {type(peers).__name__}")

    for key in ("seeds", "leechers", "complete", "incomplete"):
        if key not in response:
            continue
        count = response[key]
        if type(count) is not int:
            raise RuntimeError(f"Invalid peer count for '{key}': expected an integer, got {type(count).__name__}")
        if count < 0:
            raise RuntimeError(f"Tracker reported negative peer count for '{key}': {count}")

    if "external ip" in response:
        external_ip = response["external ip"]
        if isinstance(external_ip, bytes):
            external_ip_length = len(external_ip)
            if external_ip_length == 4:
                response["external ip"] = socket.inet_ntop(socket.AF_INET, external_ip)
            elif external_ip_length == 16:
                response["external ip"] = socket.inet_ntop(socket.AF_INET6, external_ip)
            else:
                raise RuntimeError("Invalid external IP size")

    for key, value in response.items():
        if isinstance(value, bytes):
            response[key] = value.decode()

    return response


def decode_binary_peers_list(buf: bytes, offset: int, ip_family: int) -> list[PeerInfo]:
    peers: list[PeerInfo] = []
    peer_length = 6 if ip_family == socket.AF_INET else 18
    if ip_family == socket.AF_INET6 and (len(buf) - offset) % 18 and (len(buf) - offset) % 6 == 0:
        # an IPv6 reply carrying 6-byte IPv4 entries (seen from a tracker behind Docker's proxy): read them as IPv4,
        # rather than dropping them, so what it actually hands out can be judged
        ip_family, peer_length = socket.AF_INET, 6
    binary_response = memoryview(buf)
    while offset != len(buf):
        if len(buf) < offset + peer_length:
            return peers
        ip_address = bytes(binary_response[offset : offset + peer_length - 2])
        ip_str = socket.inet_ntop(ip_family, ip_address)
        offset += peer_length - 2
        port = struct.unpack_from("!H", buf, offset)[0]
        offset += 2
        peers.append({"IP": ip_str, "port": port})
    return peers


def amp_hash_test(url: str) -> bool | None:
    """Whether an HTTP(S) tracker accepts an info hash holding byte 0x26 ('&'), sent as %26 like every client sends it.
    Some trackers percent-decode the query before splitting it on '&', so that hash reaches them cut short and is
    refused: about 1 in 13 real torrents (any hash with that byte) can't use them. True: answered normally. False:
    refused it as an invalid info hash. None: no verdict (network trouble, or refused for some other reason).
    Sent as 'stopped' so it never registers a peer; asked once a day per tracker (tracker.AMP_EVERY)."""
    h = bytearray(test_info_hash())
    h[random.randrange(20)] = 0x26
    pid = generate_peer_id()
    q = urlencode({"info_hash": bytes(h), "peer_id": pid, "port": probe_port(HTTP_PORT), "uploaded": 0, "downloaded": 0,
                   "left": 0, "compact": 1, "event": "stopped", **client_args(pid, "stopped")})
    try:
        response, content = memory_limited_get(url + "?" + q)
        if response.status_code != 200 or not content:
            return None
        reply = parse_http_tracker_response(content)
    except Exception:
        return None
    reason = reply.get("failure reason")
    if reason is None:
        return True
    reason = (reason.decode("utf-8", "replace") if isinstance(reason, bytes) else str(reason)).lower()
    return False if any(s in reason for s in ("info_hash", "info hash", "infohash")) else None


# ---- the tracker's own published stats, read once a day (tracker.stats_due). What tracker software serves on its
# announce port (checked in each project's source, 2026-10-15): opentracker /stats?mode=everything (XML); XBT the same
# request (it matches on the first letters: HTML table) and /metrics (Prometheus text); WebTorrent's bittorrent-tracker
# /stats.json; and two JSON kinds found on listed trackers (one with active/retained torrents and an uptime 't', and
# the retracker kind of tr2.trkb.ru and retracker.x2k.ru with 'annonces'). chihaya and aquatic serve theirs on their
# own default ports (6880, 9000: STATS_PORTS, user's call 2026-10-15), asked only when the announce port has none;
# torrust's needs a token, so it isn't asked. Read with an honest User-Agent. ----
STATS_UA = "newtrackon.co.nz (reads this tracker's public stats page once a day)"
STATS_KEYS = ("uptime_s", "torrents", "peers", "seeds", "leechers", "completed", "requests", "announces", "scrapes", "refused")
STATS_PATHS = ("/stats?mode=everything", "/stats.json", "/metrics")  # tried in turn at a first visit, first that works kept
STATS_PORTS = (":6880/metrics", ":9000/metrics")  # chihaya's and aquatic's default metrics ports, after STATS_PATHS
_STATS_MAX = 10**13  # anything bigger (or negative) is nonsense, not a count


def stats_url(url: str, local: bool = False, path: str = STATS_PATHS[0]) -> str:
    """A stats page for a tracker's announce URL: same host and port (a UDP tracker's over HTTP, where opentracker
    serves it). local: this server's own tracker, read on loopback, the only place it serves its stats."""
    p = urlparse(url)
    scheme = "https" if p.scheme == "https" and not local else "http"
    host = "127.0.0.1" if local else (p.hostname or "")
    port = p.port or (443 if scheme == "https" else 80)
    if path.startswith(":"):  # another port (STATS_PORTS): plain HTTP, like the metrics servers
        port, path, scheme = int(path[1:].split("/", 1)[0]), "/" + path.split("/", 1)[1], "http"
    return f"{scheme}://{'[' + host + ']' if ':' in host else host}:{port}{path}"


def _count(v: object) -> int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v < _STATS_MAX:
        return None
    return int(v)


def _derive(f: dict) -> dict[str, int]:
    """Fill peers or leechers from the other two figures, and drop what wasn't reported."""
    p, s, le = f.get("peers"), f.get("seeds"), f.get("leechers")
    if p is None and s is not None and le is not None:
        f["peers"] = s + le
    elif le is None and p is not None and s is not None and s <= p:
        f["leechers"] = p - s
    return {k: v for k, v in f.items() if v is not None}


def _ot_stats(s: str) -> dict[str, int]:
    import re

    def one(pat: str, txt: str = s) -> int | None:
        m = re.search(pat, txt, re.S)
        return _count(int(m.group(1))) if m else None

    def block(name: str) -> str:
        m = re.search(rf"<{name}>(.*?)</{name}>", s, re.S)
        return m.group(1) if m else ""

    tcp, udp = block("tcp"), block("udp")

    def both(tag: str, utag: str | None = None) -> int | None:
        a, b = one(rf"<{tag}>(\d+)</{tag}>", tcp), one(rf"<{utag or tag}>(\d+)</{utag or tag}>", udp)
        return None if a is None and b is None else (a or 0) + (b or 0)

    f = {"uptime_s": one(r"<uptime>(\d+)</uptime>"), "torrents": one(r"<torrents>\s*<count(?:_mutex)?>(\d+)<"),
         "peers": one(r"<peers>\s*<count>(\d+)<"), "seeds": one(r"<seeds>\s*<count>(\d+)<"),
         "completed": one(r"<completed>\s*<count>(\d+)<"), "requests": both("accept", "overall"),
         "announces": both("announce"), "scrapes": both("scrape"), "refused": one(r"<missmatch>(\d+)</missmatch>", udp),
         # random() at start-up, so the same for every name one running instance serves (new after a restart)
         "tracker_id": one(r"<tracker_id>(\d+)</tracker_id>")}
    return _derive(f)


def _json_stats(d: dict) -> tuple[str, dict[str, int]]:
    def first(*keys: str) -> int | None:
        return next((v for v in (_count(d.get(k)) for k in keys) if v is not None), None)

    if "peersAll" in d:  # WebTorrent's bittorrent-tracker: a peer that's both seeding and leeching counts as a seed
        s, sl = first("peersSeederOnly"), first("peersSeederAndLeecher")
        return "bittorrent-tracker", _derive({"torrents": first("torrents"), "peers": first("peersAll"),
                                              "seeds": None if s is None else s + (sl or 0), "leechers": first("peersLeecherOnly")})
    # only the names seen on real stats pages: a guess at another kind's meaning could put a figure on the wrong row
    return "other", _derive({"torrents": first("torrents"), "seeds": first("seeders", "seeds"), "leechers": first("leechers"),
                             "peers": first("peers"), "completed": first("completed"),
                             "requests": first("connections", "requests"), "announces": first("announces", "annonces"),
                             "scrapes": first("scrapes"), "refused": first("errors"),
                             # 't' is an uptime in seconds only in the kind that also has active/retained torrents
                             "uptime_s": first("uptime", *(("t",) if "active_torrents" in d else ()))})


def _prom(s: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    """Prometheus text: metric name -> [(labels, value), ...]."""
    import re
    out: dict[str, list[tuple[dict[str, str], float]]] = {}
    for line in s.splitlines():
        m = re.match(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(-?[0-9.eE+]+)(?:\s+\d+)?\s*$', line.strip())
        if m:
            try:
                v = float(m.group(3))
            except ValueError:
                continue
            labels = dict(re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"', m.group(2) or ""))
            out.setdefault(m.group(1), []).append((labels, v))
    return out


def _prom_stats(s: str) -> tuple[str, dict[str, int]] | None:
    m = _prom(s)

    def total(name: str, **want: str) -> int | None:
        xs = [v for lab, v in m.get(name, []) if all(lab.get(k) == x for k, x in want.items())]
        return _count(sum(xs)) if xs else None

    if "xbt_infohashes_count" in m:
        a = [total("xbt_requests_count", proto=p, method="announce") for p in ("http", "udp")]
        sc = [total("xbt_requests_count", proto=p, method="scrape") for p in ("http", "udp")]
        rq = [total("xbt_connections_count", proto="tcp", type="accepted"), total("xbt_connections_count", proto="udp", type="received")]
        add = lambda xs: None if all(x is None for x in xs) else sum(x or 0 for x in xs)
        return "XBT", _derive({"uptime_s": total("xbt_uptime"), "torrents": total("xbt_infohashes_count"),
                               "seeds": total("xbt_peers_count", type="seeders"), "leechers": total("xbt_peers_count", type="leechers"),
                               "announces": add(a), "scrapes": add(sc), "requests": add(rq)})
    if "chihaya_storage_infohashes_count" in m:
        dur = [x for n in ("chihaya_http_response_duration_milliseconds_count", "chihaya_udp_response_duration_milliseconds_count")
               for x in m.get(n, [])]
        by = lambda f: _count(sum(v for lab, v in dur if f(lab))) if dur else None
        return "chihaya", _derive({"torrents": total("chihaya_storage_infohashes_count"),
                                   "seeds": total("chihaya_storage_seeders_count"), "leechers": total("chihaya_storage_leechers_count"),
                                   "requests": by(lambda lab: True), "announces": by(lambda lab: lab.get("action") == "announce"),
                                   "scrapes": by(lambda lab: lab.get("action") == "scrape"),
                                   "refused": by(lambda lab: bool(lab.get("error")))})
    if "aquatic_torrents" in m:
        return "aquatic", _derive({"torrents": total("aquatic_torrents"), "peers": total("aquatic_peers"),
                                   "requests": total("aquatic_requests_total"),
                                   "announces": total("aquatic_responses_total", type="announce"),
                                   "scrapes": total("aquatic_responses_total", type="scrape")})
    return None


def _xbt_html(s: str) -> dict[str, int]:
    import re
    row = lambda label: next((_count(int(re.sub(r"\D", "", v))) for v in
                              re.findall(rf"<tr><td>{label}\s*<td class=ar>([\d,. ]+)", s) if re.sub(r"\D", "", v)), None)
    return _derive({"torrents": row("torrents"), "peers": row("peers"), "seeds": row("seeders"),
                    "leechers": row("leechers"), "announces": row("announced")})


def parse_stats(body: bytes) -> tuple[str, dict[str, int]] | None:
    """(software, figures) from a stats page: software is "opentracker", "XBT", "chihaya", "aquatic",
    "bittorrent-tracker" or "other"; None if it isn't one we can read. The page is the tracker's own text: read with
    patterns for the few figures wanted, never an XML or HTML parser."""
    import json

    s = body.decode("utf-8", "replace").strip()
    if "<stats>" in s:
        got: tuple[str, dict[str, int]] | None = ("opentracker", _ot_stats(s))
    elif "<title>XBT Tracker</title>" in s:
        got = ("XBT", _xbt_html(s))
    elif s.startswith("{"):
        try:
            d = json.loads(s)
        except ValueError:
            return None
        got = _json_stats(d) if isinstance(d, dict) else None
    else:
        got = _prom_stats(s)
    return got if got and ("torrents" in got[1] or "peers" in got[1]) else None


def _stats_get(url: str, path: str, local: bool) -> tuple[int, bytes]:
    if local:
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", urlparse(stats_url(url, True)).port, timeout=10)
        try:
            c.request("GET", path, headers={"User-Agent": STATS_UA})
            r = c.getresponse()
            return r.status, r.read(MAX_RESPONSE_SIZE + 1)
        finally:
            c.close()
    # another port may be closed or filtered (no answer at all): a shorter wait there
    resp = requests.get(stats_url(url, False, path), headers={"User-Agent": STATS_UA}, timeout=5 if path.startswith(":") else 10,
                        stream=True, allow_redirects=False)
    return resp.status_code, cast(HTTPResponse, resp.raw).read(MAX_RESPONSE_SIZE + 1, decode_content=True)


def fetch_stats(url: str, local: bool = False, path: str | None = None, ports: bool = True) -> tuple[str, dict[str, int], str] | None:
    """A tracker's own stats: (software, figures, the path that answered), or None if it publishes none we can read.
    path: the one that worked before (one request). Without it: STATS_PATHS on the announce port in turn, then (ports)
    STATS_PORTS, stopping at the first that works; when a port doesn't answer HTTP at all, its other paths are skipped.
    Public addresses only (the urllib3 connect rule); local reads this server's own tracker on loopback instead
    (opentracker: one path)."""
    cands = [path] if path else (list(STATS_PATHS[:1]) if local else list(STATS_PATHS) + (list(STATS_PORTS) if ports else []))
    dead: set[str] = set()
    for p in cands:
        port = p.split("/", 1)[0] if p.startswith(":") else ""
        if port in dead:
            continue
        try:
            status, body = _stats_get(url, p, local)
        except (OSError, requests.RequestException, HTTPError):
            dead.add(port)
            continue
        if status == 200 and body and len(body) <= MAX_RESPONSE_SIZE:
            got = parse_stats(body)
            if got:
                return got[0], got[1], p
    return None


def _announce_http_once(url: str) -> HTTPAnnounceResponse:
    logger.info("%s Scraping HTTP(S)", url)
    new_client()
    thash = test_info_hash()

    _pid = generate_peer_id()
    args_dict = {
        "info_hash": thash,
        "peer_id": _pid,
        "port": probe_port(HTTP_PORT),
        "uploaded": 0,
        "downloaded": 0,
        "left": 0,
        "compact": 1,
        **client_args(_pid),
        "ipv6": my_ipv6,
        "ipv4": my_ipv4,
    }
    arguments = urlencode(args_dict)
    url = url + "?" + arguments
    try:
        response, content = memory_limited_get(url)
    except RuntimeError:
        raise
    except requests.Timeout:
        raise RuntimeError("HTTP timeout")
    except requests.ConnectionError:
        raise RuntimeError("HTTP connection failed")
    except HTTPError, requests.RequestException:
        raise RuntimeError("Unhandled HTTP error")
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code} status code returned")

    elif not content:
        raise RuntimeError("Got empty HTTP response")

    else:
        try:
            tracker_response = parse_http_tracker_response(content)
        except (EOFError, OSError, RuntimeError, TypeError, ValueError) as e:
            raise RuntimeError(f"Failed bdecoding HTTP response: {e}")

    if "failure reason" in tracker_response:
        raise RuntimeError(f"Tracker error message: {tracker_response['failure reason']}")
    if "peers" not in tracker_response and "peers6" not in tracker_response:
        raise RuntimeError(f"Invalid response, both 'peers' and 'peers6' field are missing: {tracker_response}")
    check_peer_count(tracker_response)
    rtt.probe = ("http", thash, url.split("?", 1)[0], None, _pid)
    logger.info("%s response: %s", url, tracker_response)
    return tracker_response


# An answer that looks like a different server (an old address still in DNS: 404, 5xx, empty or non-tracker reply, or
# no reply after connecting) is retried on the tracker's other addresses. The tracker's own error message never is.
_HTTP_WRONG_SERVER = ("HTTP 404 ", "HTTP 500 ", "HTTP 502 ", "HTTP 503 ", "HTTP 504 ", "HTTP 521 ", "HTTP 522 ", "HTTP 523 ",
                      "Got empty HTTP response", "Failed bdecoding", "HTTP timeout")


def announce_http(url: str) -> HTTPAnnounceResponse:
    _conn.track, _conn.pin, _conn.last = True, None, None
    try:
        try:
            r = _announce_http_once(url)
        except RuntimeError as e:
            last = getattr(_conn, "last", None)
            if not last or not str(e).startswith(_HTTP_WRONG_SERVER):
                raise
            host, port, bad = last
            try:
                others = [i[4][0] for i in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)]
            except OSError:
                raise e
            others = [ip for ip in dict.fromkeys(others) if ip != bad and ip_is_public(ip)]
            if not others:
                raise
            addr_record(host, port, bad, False, set(others) | {bad})
            others.sort(key=lambda ip: _addr_rank(host, port, ip))
            for ip in others[:3]:
                logger.info("%s %s from %s: trying %s", url, e, bad, ip)
                _conn.pin, _conn.last = ip, None
                try:
                    r = _announce_http_once(url)
                except RuntimeError:
                    addr_record(host, port, ip, False)
                    continue
                break
            else:
                raise e
        last = getattr(_conn, "last", None)
        if last:
            addr_record(last[0], last[1], last[2], True)
        return r
    finally:
        _conn.track, _conn.pin = False, None


def check_peer_count(response: Mapping[str, object]) -> None:
    total = sum(len(cast(Sequence[object], response.get(key, []))) for key in ("peers", "peers6"))
    total += sum(cast(int, response.get(key, 0)) for key in ("seeds", "leechers", "complete", "incomplete"))
    if total > MAX_PEERS:
        raise RuntimeError(f"Tracker rejected for reporting more than {MAX_PEERS} peers for a random info hash")


# ---- per-address health (UDP): which of a tracker's published addresses answer. Addresses that answered recently are
# tried first; the tracker page lists the ones that don't (an old address left in DNS fails every client that picks it).
_ADDR_FILE = "data/addr_health.json"
ADDR_HEALTH: dict = __import__("newtrackon.store", fromlist=["load"]).load(_ADDR_FILE)  # "host:port" -> {ip: {"ok": last answer, "fails": in a row, "t": last try}}


def _addr_key(host, port):
    return f"{(host or '').lower()}:{port}"


def addr_record(host, port, ip, ok, published=None):
    """Note whether one address answered. `published`: the addresses DNS gives now (others are forgotten)."""
    k = _addr_key(host, port)
    h = ADDR_HEALTH.setdefault(k, {})
    if published is not None:
        for old in [x for x in h if x not in published]:
            h.pop(old)
    now = int(time())
    e = h.setdefault(str(ip), {"ok": 0, "fails": 0})
    if ok:
        e["ok"], e["fails"] = now, 0
    else:
        e["fails"] = int(e.get("fails", 0)) + 1
    e["t"] = now
    from newtrackon import store
    store.save(ADDR_HEALTH, _ADDR_FILE)  # never raises: a failed save mustn't look like the tracker failing


def _addr_rank(host, port, ip):
    """Known-good first (most recent answer first), then never tried, then failing (fewest failures first)."""
    e = (ADDR_HEALTH.get(_addr_key(host, port)) or {}).get(str(ip))
    if e and not e.get("fails") and e.get("ok"):
        return (0, -int(e["ok"]))
    if not e:
        return (1, 0)
    return (2, int(e.get("fails", 0)))


def ordered_addrs(host, port, family=0, socktype=socket.SOCK_DGRAM):
    """getaddrinfo, one entry per address, the best bet first (see _addr_rank). Raises OSError like getaddrinfo."""
    uniq = []
    for r in socket.getaddrinfo(host, port, family, socktype):
        if all(r[4][0] != u[4][0] for u in uniq):
            uniq.append(r)
    return sorted(uniq, key=lambda r: _addr_rank(host, port, r[4][0]))


UDP_RESEND = (3.0, 6.0)  # resend a UDP request if no reply after 3 s and 6 s (BEP 15 clients retransmit too)


def _udp_xchg(sock, req: bytes, total: float = 10.0) -> tuple[bytes, float]:
    """Send req, resending it at UDP_RESEND while no reply has come, within `total` seconds. One lost packet must not
    fail a check. Replies that aren't for this request (another transaction ID) are skipped. Returns (reply, time of the
    last send) so latency is measured from the copy that was answered (near enough). Raises TimeoutError."""
    t_start = time()
    sends = [0.0] + [t for t in UDP_RESEND if t < total]
    tid = req[12:16]
    t_sent = t_start
    for i, at in enumerate(sends):
        t_sent = time()
        sock.sendall(req)
        until = t_start + (sends[i + 1] if i + 1 < len(sends) else total)
        while True:
            left = until - time()
            if left <= 0:
                break
            sock.settimeout(left)
            try:
                buf = sock.recv(2048)
            except TimeoutError:  # socket.timeout is the same class
                break
            if buf[4:8] == tid:
                return buf, t_sent
    raise TimeoutError("UDP timeout")


def announce_udp(udp_url: str) -> tuple[UDPAnnounceResponse, str | None]:
    parsed_tracker = urlparse(udp_url)
    logger.info("%s Scraping UDP", udp_url)
    new_client()
    thash = test_info_hash()
    peer_id = generate_peer_id()
    ip: str | None = None
    try:
        getaddr_responses: Sequence[AddrInfo] = socket.getaddrinfo(
            parsed_tracker.hostname, parsed_tracker.port, 0, socket.SOCK_DGRAM
        )
    except OSError as err:
        raise RuntimeError(f"UDP error: {err}")

    last_error = RuntimeError("UDP announce failed")
    # Each attempt goes to the next published address, alternating IPv4/IPv6, so one dead record (an old address
    # still in DNS) can't fail the check: up to 4 attempts, and at least 2 (the same address twice if there's one).
    _uniq: list[AddrInfo] = []
    for r in getaddr_responses:
        if all(r[4][0] != u[4][0] for u in _uniq):
            _uniq.append(r)
    _fa = [r for r in _uniq if r[0] == _uniq[0][0]] if _uniq else []
    _fb = [r for r in _uniq if _uniq and r[0] != _uniq[0][0]]
    _addrs = [r for pair in __import__("itertools").zip_longest(_fa, _fb) for r in pair if r is not None]
    _addrs.sort(key=lambda r: _addr_rank(parsed_tracker.hostname, parsed_tracker.port, r[4][0]))  # known-good first (stable)
    _published = {r[4][0] for r in _uniq}
    for attempt in range(max(2, min(4, len(_addrs)))):
        logger.info("%s UDP attempt %d", udp_url, attempt + 1)

        sock: socket.socket | None = None
        k = attempt % len(_addrs) if _addrs else 0
        _order = _addrs[k:] + _addrs[:k]  # this attempt's address first; the rest only if it can't even be connected to
        for res in _order:
            af, socktype, proto, _, sa = res
            ip = str(sa[0])
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(10)
            except OSError:
                sock = None
                continue
            try:
                require_public(sa)
                sock.connect(sa)
            except OSError:
                sock.close()
                sock = None
                continue
            break
        if sock is None:
            raise RuntimeError("UDP connection error")

        try:
            # Get connection ID
            req, transaction_id = udp_create_binary_connection_request()
            _t0 = time()
            buf, _t_sent = _udp_xchg(sock, req, 10.0)
            _rtt_ms = int((time() - _t_sent) * 1000)
            connection_id = udp_parse_connection_response(buf, transaction_id)

            # Announce
            req, transaction_id = udp_create_announce_request(connection_id, thash, peer_id, port=probe_port(0x76FD))
            buf, _ = _udp_xchg(sock, req, 10.0)
            ip_family = sock.family
            sock.close()

            parsed_response = udp_parse_announce_response(buf, transaction_id, ip_family)
            check_peer_count(parsed_response)
            rtt.ms = _rtt_ms
            rtt.probe = ("udp", thash, af, sa, peer_id)
            logger.info("%s response: %s", udp_url, parsed_response)
            addr_record(parsed_tracker.hostname, parsed_tracker.port, ip, True, _published)
            return parsed_response, ip
        except ConnectionRefusedError:
            last_error = RuntimeError("UDP connection failed")
        except TimeoutError:
            last_error = RuntimeError("UDP timeout")
        except OSError as err:
            last_error = RuntimeError(f"UDP error: {err}")
        except RuntimeError as err:
            last_error = err
        addr_record(parsed_tracker.hostname, parsed_tracker.port, ip, False, _published)
        sock.close()

    raise last_error


def udp_create_binary_connection_request() -> tuple[bytes, int]:
    connection_id = 0x41727101980  # default connection id
    action = 0x0  # action (0 = give me a new connection id)
    transaction_id = udp_get_transaction_id()
    buf = struct.pack("!q", connection_id)  # first 8 bytes is connection id
    buf += struct.pack("!i", action)  # next 4 bytes is action
    buf += struct.pack("!i", transaction_id)  # next 4 bytes is transaction id
    return buf, transaction_id


def udp_parse_connection_response(buf: bytes, sent_transaction_id: int) -> int | None:
    if len(buf) < 16:
        raise RuntimeError(f"Wrong response length getting connection id: {len(buf)}")
    action = struct.unpack_from("!i", buf)[0]  # first 4 bytes is action

    res_transaction_id = struct.unpack_from("!i", buf, 4)[0]  # next 4 bytes is transaction id
    if res_transaction_id != sent_transaction_id:
        raise RuntimeError(
            f"Transaction ID doesn't match in connection response. Expected {sent_transaction_id}, got {res_transaction_id}"
        )

    if action == 0x0:
        connection_id = struct.unpack_from("!q", buf, 8)[0]  # unpack 8 bytes from byte 8, should be the connection_id
        return connection_id
    elif action == 0x3:
        raise RuntimeError(f"Error while trying to get a connection response: {udp_error_text(buf)}")


def udp_error_text(buf: bytes) -> str:
    """The message in a UDP tracker error reply (action 3): everything after the 8-byte header (BEP 15).
    It used to be read as a single byte, so only its first letter was ever shown."""
    return buf[8:208].decode("utf-8", "replace").strip("\x00 \r\n") or "(no message)"


def udp_create_announce_request(connection_id: int | None, thash: bytes, peer_id: bytes, left: int = 0, port: int = 0x76FD, event: int = 2,
                                num_want: int | None = None) -> tuple[bytes, int]:
    action = 0x1  # action (1 = announce)
    transaction_id = udp_get_transaction_id()
    buf = struct.pack("!q", connection_id)  # first 8 bytes is connection id
    buf += struct.pack("!i", action)  # next 4 bytes is action
    buf += struct.pack("!i", transaction_id)  # followed by 4 byte transaction id
    buf += struct.pack("!20s", thash)  # hash
    buf += struct.pack("!20s", peer_id)
    buf += struct.pack("!q", 0x0)  # number of bytes downloaded
    buf += struct.pack("!q", left)  # number of bytes left
    buf += struct.pack("!q", 0x0)  # number of bytes uploaded
    buf += struct.pack("!i", event)  # event: 0 none, 1 completed, 2 started, 3 stopped
    buf += struct.pack("!i", 0x0)  # IP address set to 0. Response received to the sender of this packet
    key = struct.unpack("!i", hashlib.sha1(peer_id).digest()[:4])[0]  # the client's key: the same for all its announces
    buf += struct.pack("!i", key)
    # peers wanted: what the real client asks for (BEP 15 allows -1 for the tracker's default; real clients send a number)
    buf += struct.pack("!i", numwant(peer_id, event == 3) if num_want is None else num_want)
    buf += struct.pack("!H", port)  # port on which response will be sent
    return buf, transaction_id


def udp_parse_announce_response(buf: bytes, sent_transaction_id: int, ip_family: socket.AddressFamily) -> UDPAnnounceResponse:
    if len(buf) < 20:
        raise RuntimeError(f"Wrong response length while announcing: {len(buf)}")
    action = struct.unpack_from("!i", buf)[0]  # first 4 bytes is action
    res_transaction_id = struct.unpack_from("!i", buf, 4)[0]  # next 4 bytes is transaction id
    if res_transaction_id != sent_transaction_id:
        raise RuntimeError(
            f"Transaction ID doesnt match in announce response! Expected {sent_transaction_id}, got {res_transaction_id}"
        )
    if action == 0x1:
        offset = 8  # next 4 bytes after action is transaction_id, so data doesnt start till byte 8
        interval = struct.unpack_from("!i", buf, offset)[0]
        offset += 4
        leechers = struct.unpack_from("!i", buf, offset)[0]
        offset += 4
        seeds = struct.unpack_from("!i", buf, offset)[0]
        offset += 4
        for key, count in (("leechers", leechers), ("seeds", seeds)):
            if count < 0:
                raise RuntimeError(f"Tracker reported negative peer count for '{key}': {count}")
        peers = decode_binary_peers_list(buf, offset, ip_family)
        return {"interval": interval, "leechers": leechers, "seeds": seeds, "peers": peers}
    # an error occured, try and extract the error string
    raise RuntimeError(f"Error while announcing: {udp_error_text(buf)}")


def udp_get_transaction_id() -> int:
    return int(random.randrange(0, 255))


def get_server_ip(ip_version: str) -> str:
    # -m bounds the whole transfer: without it a stalled answer would hold the start-up forever
    return subprocess.check_output(["curl", "-s", "-m", "15", "-" + ip_version, "https://icanhazip.com/"]).decode("utf-8").strip()


def memory_limited_get(url: str) -> tuple[requests.Response, bytes]:
    response = requests.get(url, headers=headers(), timeout=10, stream=True, allow_redirects=False)
    raw = cast(HTTPResponse, response.raw)
    content = raw.read(MAX_RESPONSE_SIZE + 1, decode_content=True)
    if len(content) > MAX_RESPONSE_SIZE:
        raise RuntimeError("HTTP response size above 1 MB")
    return response, content


def redact_origin(response: str) -> str:
    if my_ipv4:
        response = response.replace(my_ipv4, "v4-redacted")
    if my_ipv6:
        response = response.replace(my_ipv6, "v6-redacted")
    for port in to_redact + ([str(rtt.probe_port)] if getattr(rtt, "probe_port", None) else []):
        response = response.replace(port, "redacted")
    return response


def _probe_peers(resp):
    """Every peer in a reply as a dict with str keys. A non-compact reply (a list of dictionaries, which some trackers send
    even when asked for compact, e.g. l2.mxrepo.com) comes back from bdecode with bytes keys (b'ip', b'port'): read as
    str keys they had no address and no port, so our own two test clients counted as fake peers (a false Up/Bad)."""
    def norm(x):
        return {(k.decode("ascii", "replace") if isinstance(k, bytes) else k): v for k, v in x.items()}
    return [norm(x) for x in list(resp.get("peers", []) or []) + list(resp.get("peers6", []) or []) if isinstance(x, dict)]


def _peer_ip(x):
    ip = x.get("IP", x.get("ip", ""))
    return ip.decode("ascii", "replace") if isinstance(ip, bytes) else str(ip)


def _is_ours(ip: str) -> bool | None:
    """Is ip this server's own address (IPv4 exactly, IPv6 within its /64)? None if our addresses aren't known."""
    import ipaddress as _ia
    if not (my_ipv4 or my_ipv6):
        return None
    try:
        a = _ia.ip_address(str(ip).split("%")[0])
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        if a.version == 4:
            return bool(my_ipv4) and a == _ia.ip_address(my_ipv4)
        return bool(my_ipv6) and a in _ia.ip_network(my_ipv6 + "/64", strict=False)
    except ValueError:
        return False


def _a_ok(ip: str) -> bool:
    """Client A came back with an address peers could reach it on: ours (or, if ours aren't known, any public one)."""
    ours = _is_ours(ip)
    return ip_is_public(ip) if ours is None else ours


def _probe_eval(resp, want, extra, a_ok=None):
    """Judge what client B was handed. a_ok(ip): is that client A's real address (default: this server's own)."""
    _a_ok = a_ok or globals()["_a_ok"]
    peers = _probe_peers(resp)
    # Only our own probe clients can know this random hash: anything else is fake by the tracker.
    extra["foreign"] = sum(1 for x in peers if x.get("port") not in (want, want + 1))
    seeds = resp.get("seeds", resp.get("complete"))
    leech = resp.get("leechers", resp.get("incomplete"))
    extra["inflated"] = (seeds, leech) if isinstance(seeds, int) and isinstance(leech, int) and (seeds > 2 or leech > 2) else None
    a_entries = [x for x in peers if x.get("port") == want]
    # client A must come back with its own address: a private one (172.17.0.1, 10.x...) or someone else's public one (a CDN
    # or proxy in front, Cloudflare) means the tracker never sees clients' real addresses, and nobody could connect to that peer
    hidden = [_peer_ip(x) for x in a_entries if not _a_ok(_peer_ip(x))]
    extra["nat_ip"] = hidden[0] if hidden and len(hidden) == len(a_entries) else None
    # B handed back only itself, never A: A's announce went to a different server than B's (separate tracker instances
    # behind one name or load balancer, not sharing swarms)
    extra["split"] = not a_entries and any(x.get("port") == want + 1 for x in peers)
    ok = any(_a_ok(_peer_ip(x)) for x in a_entries)
    # what B was handed, for the tracker page (never the VPN exit's address: only a bad address the tracker gave for A)
    extra["seen"] = {"a": "ok" if ok else (("other" if ip_is_public(hidden[0]) else "private") if hidden else None),
                     "a_ip": None if ok or not hidden else hidden[0], "self": extra["split"] or any(x.get("port") == want + 1 for x in peers),
                     "foreign": extra["foreign"], "seeds": seeds if isinstance(seeds, int) else None,
                     "leech": leech if isinstance(leech, int) else None}
    return ok


def _probe_src(family):
    """Source IP for the second test client (the AirVPN exit), from data/probe_src.json; None = no tunnel."""
    try:
        import json as _pj
        with open("data/probe_src.json") as f:
            d = _pj.load(f)
        return d.get("ip6" if family == socket.AF_INET6 else "ip4") or None
    except Exception:
        return None


_PREF_FILE = "data/probe_pref.json"
_PREF: dict = __import__("newtrackon.store", fromlist=["load"]).load(_PREF_FILE)


def _pref_set(key, src):
    """Remember which VPN exit this tracker last answered, so it is tried first next time."""
    if _PREF.get(key) == src:
        return
    _PREF[key] = src
    from newtrackon import store
    store.save(_PREF, _PREF_FILE)


def _http_ann(url, src, thash, pid, left, port, event):
    """One HTTP(S) announce for the delayed peer test, from source address src."""
    s_ = requests.Session()
    ad = _SrcAdapter(src)
    s_.mount("http://", ad)
    s_.mount("https://", ad)
    args = {"info_hash": thash, "peer_id": pid, "port": port, "uploaded": 0, "downloaded": 0, "left": left, "compact": 1,
            **client_args(pid, event)}
    if event:
        args["event"] = event
    r = s_.get(url + "?" + urlencode(args), headers=headers(), timeout=10, allow_redirects=False)
    content = r.content[:65536]
    if r.status_code != 200 or not content:
        raise RuntimeError("HTTP error")
    resp = parse_http_tracker_response(content)
    if "failure reason" in resp:
        raise RuntimeError("failure reason")
    return resp


def delayed_start(url: str, fam_name: str) -> dict | None:
    """Delayed peer test, part 1: client A (this server) announces a fresh random torrent and stays registered. Part 2
    (delayed_finish), minutes later, checks the tracker still hands A out: catches trackers that forget peers within
    seconds or minutes, which pass the instant test but never let real clients (announcing every 30 min) meet."""
    from urllib.parse import urlparse as _up
    p = _up(url)
    fam = socket.AF_INET6 if fam_name == "v6" else socket.AF_INET
    saved = (getattr(rtt, "profile", None), getattr(rtt, "probe_port", None))  # the running check keeps its own client
    new_client()
    port, thash, pid = probe_port(0x76FD), test_info_hash(), generate_peer_id()
    prof = list(getattr(rtt, "profile", None) or ())
    try:
        if p.scheme == "udp":
            sa = ordered_addrs(p.hostname, p.port, fam)[0][4]
            s_, ann = _udp_session(fam, sa, None)
            try:
                ann(pid, 0, port, 2, thash)
            finally:
                s_.close()
        else:
            socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80), fam)
            sa = None
            _http_ann(url, "0.0.0.0" if fam == socket.AF_INET else "::", thash, pid, 0, port, "started")
    except Exception:
        return None
    finally:
        rtt.profile, rtt.probe_port = saved
    return {"url": url, "fam": fam_name, "sa": sa, "thash": thash.hex(), "pid": pid.decode(), "port": port, "profile": prof}


def delayed_finish(st: dict) -> tuple[bool | None, dict]:
    """Delayed peer test, part 2: client B (a VPN exit) must now be handed A. (ok or None if no exit answered, extra)."""
    from urllib.parse import urlparse as _up
    p = _up(st["url"])
    fam = socket.AF_INET6 if st["fam"] == "v6" else socket.AF_INET
    if st.get("profile"):
        rtt.profile = tuple(st["profile"])
    rtt.probe_port = st["port"]
    thash, pid_a, want = bytes.fromhex(st["thash"]), st["pid"].encode(), st["port"]
    pid_b = generate_peer_id()
    extra: dict = {}
    ok = None
    for src in _probe_srcs(fam, st["url"] if p.scheme != "udp" else None):
        try:
            if p.scheme == "udp":
                sb, annb = _udp_session(fam, tuple(st["sa"]), src)
                try:
                    resp = annb(pid_b, 1, want + 1, 2, thash)
                    try:
                        annb(pid_b, 1, want + 1, 3, thash)
                    except Exception:
                        pass
                finally:
                    sb.close()
            else:
                resp = _http_ann(st["url"], src, thash, pid_b, 1, want + 1, "started")
                try:
                    _http_ann(st["url"], src, thash, pid_b, 1, want + 1, "stopped")
                except Exception:
                    pass
            ok = _probe_eval(resp, want, extra)
            break
        except Exception:
            continue
    try:  # retire client A
        if p.scheme == "udp":
            sa_, anna = _udp_session(fam, tuple(st["sa"]), None)
            try:
                anna(pid_a, 0, want, 3, thash)
            finally:
                sa_.close()
        else:
            _http_ann(st["url"], "0.0.0.0" if fam == socket.AF_INET else "::", thash, pid_a, 0, want, "stopped")
    except Exception:
        pass
    return ok, extra


def _probe_srcs(family, key=None):
    """Every VPN exit source IP for this family: the one this tracker last answered first, the rest shuffled."""
    try:
        import json as _pj
        import random as _pr
        with open("data/probe_src.json") as f:
            d = _pj.load(f)
        k = "ip6" if family == socket.AF_INET6 else "ip4"
        l = [x.get(k) for x in d.get("all", [])] or [d.get(k)]
        l = [x for x in l if x]
        _pr.shuffle(l)
        pref = _PREF.get(key) if key else None
        if pref in l:
            l.remove(pref)
            l.insert(0, pref)
        return l if len(l) > 1 else l * 2  # single exit: try it twice
    except Exception:
        return []


class _SrcAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, src, **kw):
        self._src = src
        super().__init__(**kw)

    def init_poolmanager(self, *args, **kw):
        kw["source_address"] = (self._src, 0)
        return super().init_poolmanager(*args, **kw)


def _udp_session(family, sa, src):
    s = socket.socket(family, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        if src:
            s.bind((src, 0))
        require_public(sa)
        s.connect(sa)
        req, tid = udp_create_binary_connection_request()
        cid = udp_parse_connection_response(_udp_xchg(s, req, 5.0)[0], tid)
    except Exception:
        s.close()
        raise

    def ann(peer_id, left, port, event, th):
        rq, t = udp_create_announce_request(cid, th, peer_id, left=left, port=port, event=event)
        return udp_parse_announce_response(_udp_xchg(s, rq, 5.0)[0], t, s.family)

    return s, ann


def _swarm_empty(resp, want):
    """A same-IP second client's reply: True when the tracker isn't tracking the swarm at all (no peers, and nobody counted,
    right after our seed announced). That can only be a failure; anything else from a same-IP client proves nothing."""
    if any(x.get("port") == want for x in _probe_peers(resp)):
        return False
    counts = [resp.get(k) for k in ("seeds", "leechers", "complete", "incomplete")]
    return not _probe_peers(resp) and not any(isinstance(c, int) and c > 0 for c in counts)


def peer_probe(only_family: int | None = None, cid: bool = False) -> bool | None:
    """Authenticity tests on the random hash the check just announced from the VPS (as seeder A).
    The second client B announces from a DIFFERENT IP (the AirVPN exit), so trackers that merge
    clients sharing an IP can't fail unfairly. No tunnel -> peer test is n/a (never a fail).
    peer test  - B must be handed A;  fake peers - nothing else may appear; counts ~1/1;
    stale      - after A sends 'stopped', B must no longer be handed A;
    cid (UDP)  - only if cid: an announce with a made-up connection ID must be refused (BEP 15). It's the one request
                 no real client sends, so the check asks for it once a day (tracker.CID_EVERY), not every time."""
    p = getattr(rtt, "probe", None)
    extra = {"foreign": None, "inflated": None, "stale": None, "cid_ok": None}
    rtt.probe_extra = extra
    if not p:
        return None
    kind, thash, a, b, pid_a = p
    pid_b = generate_peer_id()
    if kind == "udp":
        extra["fam"] = "v6" if a == socket.AF_INET6 else "v4"  # the family this test ran over
    sleep = __import__("time").sleep
    if kind == "udp":
        want = probe_port(0x76FD)
        ok = None
        sb = sa_ = None
        fb = False
        try:
            _pk = f"{b[0]}:{b[1]}"
            for src in _probe_srcs(a, _pk):  # preferred exit first, then the rest until one answers
                try:
                    sb, annb = _udp_session(a, b, src)
                    ok = _probe_eval(annb(pid_b, 1, want + 1, 2, thash), want, extra)
                    _pref_set(_pk, src)
                    break
                except Exception:
                    if sb:
                        sb.close()
                    sb = None
                    sleep(0.5)
            if ok is None:
                # No VPN exit got an answer: no verdict. (A second client from this server's own IP can't prove a pass: a
                # tracker that only shares peers within one IP passes that, though real users never meet. It can prove a
                # failure: a tracker that counts nobody right after our seed announced isn't tracking anything.)
                extra["exit_blocked"] = True
                try:
                    sb, annb = _udp_session(a, b, None)
                    if _swarm_empty(annb(pid_b, 1, want + 1, 2, thash), want):
                        ok, extra["same_ip_fail"] = False, True
                        extra["seen"] = {"swarm_empty": True}
                except Exception:
                    pass
            sa_, anna = _udp_session(a, b, None)
            try:
                if ok:
                    anna(pid_a, 0, want, 3, thash)
                    extra["stale"] = any(x.get("port") == want for x in _probe_peers(annb(pid_b, 1, want + 1, 0, thash)))
                if sb:
                    annb(pid_b, 1, want + 1, 3, thash)
            except Exception:
                pass
            if fb and extra.get("stale"):  # same-IP pass whose peer outlives "stopped" = echoed IP entry, not real peer sharing
                ok, extra["stale"], extra["inconclusive"] = None, None, True  # a fallback result only ever counts as a pass, never a fail
            if cid:
                try:
                    bogus = struct.unpack("!q", urandom(8))[0]
                    rq, t = udp_create_announce_request(bogus, test_info_hash(), generate_peer_id(), left=1, port=want + 2, event=2)
                    sa_.settimeout(3)
                    sa_.sendall(rq)
                    try:
                        udp_parse_announce_response(sa_.recv(2048), t, sa_.family)
                        extra["cid_ok"] = False
                    except Exception:
                        extra["cid_ok"] = True
                except OSError:
                    pass
        except Exception:
            pass
        finally:
            for s_ in (sb, sa_):
                if s_:
                    s_.close()
        return ok

    want = probe_port(HTTP_PORT)
    from urllib.parse import urlparse as _up
    _u = _up(a)
    host, hport = _u.hostname, _u.port or (443 if _u.scheme == "https" else 80)

    def hsess(src):
        s_ = requests.Session()
        ad = _SrcAdapter(src)
        s_.mount("http://", ad)
        s_.mount("https://", ad)
        return s_

    def hann(sess, peer_id, left, port, event):
        args = {"info_hash": thash, "peer_id": peer_id, "port": port, "uploaded": 0, "downloaded": 0, "left": left, "compact": 1,
                **client_args(peer_id, event)}
        if event:
            args["event"] = event
        response = sess.get(a + "?" + urlencode(args), headers=headers(), timeout=10, allow_redirects=False)
        content = response.content[:65536]
        if response.status_code != 200 or not content:
            raise RuntimeError("probe: HTTP error")
        r = parse_http_tracker_response(content)
        if "failure reason" in r:
            raise RuntimeError("probe: failure reason")
        return r

    # A and B must share an address family: trackers only hand out peers of the asker's family.
    fam = sa_s = None
    cant_run = False  # the test couldn't run on some family for a reason of ours (no exit) or its refusal of A
    for f in (socket.AF_INET, socket.AF_INET6):
        if only_family and f != only_family:
            continue
        if not _probe_src(f):
            cant_run = True  # no VPN exit for this family: a limit of our test, never the tracker's fault
            continue
        try:
            socket.getaddrinfo(host, hport, f)
        except Exception:
            continue  # no address in this family
        try:
            s_try = hsess("0.0.0.0" if f == socket.AF_INET else "::")  # A = VPS, pinned to this family
            hann(s_try, pid_a, 0, want, "started")
        except Exception:
            # this family is dead, or the tracker refused client A's announce straight after the main one (a minimum
            # interval enforced): either way the test couldn't run here, which says nothing about sharing peers
            cant_run = True
            continue
        fam, sa_s = f, s_try
        break
    if fam is None:
        if cant_run:
            extra["exit_blocked"] = True  # as when no exit gets an answer: doesn't count towards "7 days inconclusive"
        return None
    extra["fam"] = "v6" if fam == socket.AF_INET6 else "v4"  # the family this test ran over
    ok = None
    fb = False
    sb_s = None
    for src in _probe_srcs(fam, a):  # preferred exit first, then the rest until one answers
        try:
            s_try = hsess(src)
            ok = _probe_eval(hann(s_try, pid_b, 1, want + 1, "started"), want, extra)
            sb_s = s_try
            _pref_set(a, src)
            break
        except Exception:
            sleep(0.5)
    if ok is None:
        # No VPN exit got an answer: no verdict, unless a same-IP second client shows it tracks nobody (see the UDP branch)
        extra["exit_blocked"] = True
        try:
            sb_s = hsess("0.0.0.0" if fam == socket.AF_INET else "::")
            if _swarm_empty(hann(sb_s, pid_b, 1, want + 1, "started"), want):
                ok, extra["same_ip_fail"] = False, True
                extra["seen"] = {"swarm_empty": True}
            hann(sb_s, pid_b, 1, want + 1, "stopped")
        except Exception:
            pass
        try:
            hann(sa_s, pid_a, 0, want, "stopped")
        except Exception:
            pass
        return ok
    try:
        if ok:
            hann(sa_s, pid_a, 0, want, "stopped")
            try:  # also retire the main check's own registration (other family / ipv4+ipv6 params)
                memory_limited_get(a + "?" + urlencode({"info_hash": thash, "peer_id": pid_a, "port": want, "uploaded": 0,
                    "downloaded": 0, "left": 0, "compact": 1, **client_args(pid_a, "stopped"), "event": "stopped",
                    "ipv6": my_ipv6, "ipv4": my_ipv4}))
            except Exception:
                pass
            extra["stale"] = any(x.get("port") == want for x in _probe_peers(hann(sb_s, pid_b, 1, want + 1, "")))
        hann(sb_s, pid_b, 1, want + 1, "stopped")
    except Exception:
        pass
    if fb and extra.get("stale"):  # same-IP pass whose peer outlives "stopped" = echoed IP entry, not real peer sharing
        ok, extra["stale"], extra["inconclusive"] = None, None, True  # a fallback result only ever counts as a pass, never a fail
    return ok


_EXIT_PUB: dict = {}  # (source address, family) -> (public address, when looked up, AirVPN server): what trackers see
EXIT_PUB_TTL = 12 * 3600


def _exit_endpoint(src):
    """The AirVPN server the exit with this source address is on now: data/exits.json, rewritten whenever the VPS moves
    a tunnel to another server (airvpn-rotate.sh, every 6 hours each)."""
    return next((e.get("endpoint") for e in (_exits() or {}).values() if src in (e.get("src4"), e.get("src6"))), None)


def _exit_public(src, family, fresh=False):
    """The public address a VPN exit's traffic comes from, looked up through that exit (the same service run.py asks
    for this server's own address) and kept 12 hours, or until the exit moves to another server (fresh: look it up
    again now). None if the lookup fails. (data/probe_src.json's hand-written exit4/exit6 are out of date: unused.)"""
    import ipaddress as _ia
    now, ep = time(), _exit_endpoint(src)
    hit = _EXIT_PUB.get((src, family))
    if hit and not fresh and now - hit[1] < EXIT_PUB_TTL and hit[2] == ep:
        return hit[0]
    pub = None
    try:
        ss = requests.Session()
        ad = _SrcAdapter(src)
        ss.mount("https://", ad)
        host = "ipv6.icanhazip.com" if family == socket.AF_INET6 else "ipv4.icanhazip.com"
        txt = ss.get("https://%s/" % host, timeout=8).text.strip()
        a = _ia.ip_address(txt)
        if a.is_global and a.version == (6 if family == socket.AF_INET6 else 4):
            pub = str(a)
    except Exception:
        pass
    if pub:
        _EXIT_PUB[(src, family)] = (pub, now, ep)
    return pub


def _exit_pairs(family):
    """[(source address, public address)] of each VPN exit for this family (data/probe_src.json 'all')."""
    try:
        import json as _pj
        with open("data/probe_src.json") as f:
            d = _pj.load(f)
    except Exception:
        return []
    k = "ip6" if family == socket.AF_INET6 else "ip4"
    return [(x.get(k), _exit_public(x.get(k), family)) for x in d.get("all", []) if x.get(k)]


def _same_addr(ip, want):
    """ip is `want`: IPv4 exactly, IPv6 within want's /64."""
    import ipaddress as _ia
    try:
        a, b = _ia.ip_address(str(ip).split("%")[0]), _ia.ip_address(str(want))
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    if a.version != b.version:
        return False
    return a == b if a.version == 4 else a in _ia.ip_network(f"{b}/64", strict=False)


def peer_probe_exits(url):
    """The peer test with both clients on VPN exits, for a tracker that doesn't answer this server but answers them (it
    blocks this server, or the route from here is broken): client A announces from one exit, client B from another,
    and B must be handed A at that exit's public address. Like peer_probe: ok, and the details in rtt.probe_extra.
    None with exit_blocked (our limit, never held against the tracker) when it can't be run or can't be judged here:
    fewer than two exits, no exit got an answer, or A came back at a public address that isn't its exit's, even
    looked up again (a proxy in front)."""
    from urllib.parse import urlparse as _up
    p = _up(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    udp = p.scheme == "udp"
    extra = {"foreign": None, "inflated": None, "stale": None, "cid_ok": None, "exits_only": True}
    rtt.probe_extra = extra
    new_client()
    for fam, name in ((socket.AF_INET, "v4"), (socket.AF_INET6, "v6")):
        pairs = [x for x in _exit_pairs(fam) if x[1]]
        if len(pairs) < 2:
            continue
        try:
            addrs = ordered_addrs(p.hostname, port, fam, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM)
        except OSError:
            continue
        if not addrs:
            continue
        sa = addrs[0][4]
        want, thash = probe_port(0x76FD if udp else HTTP_PORT), test_info_hash()
        pid_a, pid_b = generate_peer_id(), generate_peer_id()
        for (src_a, pub_a), (src_b, _pub_b) in ((pairs[0], pairs[1]), (pairs[1], pairs[0])):
            try:
                if udp:
                    sa_s, ann_a = _udp_session(fam, sa, src_a)
                    try:
                        ann_a(pid_a, 0, want, 2, thash)
                        sb_s, ann_b = _udp_session(fam, sa, src_b)
                        try:
                            resp = ann_b(pid_b, 1, want + 1, 2, thash)
                            for f_, pid, prt, left in ((ann_a, pid_a, want, 0), (ann_b, pid_b, want + 1, 1)):
                                try:
                                    f_(pid, left, prt, 3, thash)  # stopped: don't leave our clients in its swarm
                                except Exception:
                                    pass
                        finally:
                            sb_s.close()
                    finally:
                        sa_s.close()
                else:
                    def hann(src, pid, left, prt, event):
                        ss = requests.Session()
                        ad = _SrcAdapter(src)
                        ss.mount("http://", ad)
                        ss.mount("https://", ad)
                        q = {"info_hash": thash, "peer_id": pid, "port": prt, "uploaded": 0, "downloaded": 0, "left": left,
                             "compact": 1, **client_args(pid, event), "event": event}
                        r = ss.get(url + "?" + urlencode(q), headers=headers(), timeout=10, allow_redirects=False)
                        if r.status_code != 200 or not r.content:
                            raise RuntimeError("probe: HTTP error")
                        d = parse_http_tracker_response(r.content[:65536])
                        if "failure reason" in d:
                            raise RuntimeError("probe: failure reason")
                        return d
                    hann(src_a, pid_a, 0, want, "started")
                    resp = hann(src_b, pid_b, 1, want + 1, "started")
                    for src, pid, prt, left in ((src_a, pid_a, want, 0), (src_b, pid_b, want + 1, 1)):
                        try:
                            hann(src, pid, left, prt, "stopped")
                        except Exception:
                            pass
            except Exception:
                continue  # that exit got no answer: try the pair the other way round
            extra["fam"] = name
            ok = _probe_eval(resp, want, extra, a_ok=lambda ip, pub=pub_a: _same_addr(ip, pub))
            seen = extra.get("seen") or {}
            if not ok and seen.get("a") == "other":
                pub_now = _exit_public(src_a, fam, fresh=True)  # the exit may have moved since we looked it up
                if pub_now and pub_now != pub_a:
                    ok = _probe_eval(resp, want, extra, a_ok=lambda ip, pub=pub_now: _same_addr(ip, pub))
                    seen = extra.get("seen") or {}
            if not ok and seen.get("a") == "other":
                # A came back at a public address that isn't its exit's: a proxy in front, or our exit list is out of
                # date. Can't tell from here, so no verdict, and it's never held against the tracker
                logger.warning("%s exits-only peer test: client A came back at %s, not its exit's address (exit list out of date?)",
                               url, seen.get("a_ip"))
                extra["exit_blocked"], extra["nat_ip"], extra["seen"] = True, None, None
                return None
            return ok
    extra["exit_blocked"] = True  # couldn't run here: our limit
    return None


def _families(url):
    """[(family, exits.json source key)] for each IP family the tracker's name has an address in."""
    p = urlparse(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    out = []
    for fam, key in ((socket.AF_INET, "src4"), (socket.AF_INET6, "src6")):
        try:
            if socket.getaddrinfo(p.hostname, port, fam):
                out.append((fam, key))
        except OSError:
            continue
    return out


def _genuine(url, fam, src):
    """One announce of a fresh random torrent over one IP family, from source address src (None: this server's own), and
    (response, ms) if it's a genuine tracker answer: not its own error message (a whitelist's refusal, a ban), not an
    error page, not a made-up crowd. Raises otherwise. The client leaves again at once ('stopped')."""
    p = urlparse(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    new_client()  # this thread's own client: the check running in the caller's thread keeps its own
    thash, pid = test_info_hash(), generate_peer_id()
    t0 = time()
    if p.scheme == "udp":
        prt = probe_port(0x76FD)
        s_, ann = _udp_session(fam, ordered_addrs(p.hostname, port, fam, socket.SOCK_DGRAM)[0][4], src)
        try:
            resp = ann(pid, 0, prt, 2, thash)  # an error reply (action 3) raises
            ms = int((time() - t0) * 1000)
            try:
                ann(pid, 0, prt, 3, thash)
            except Exception:
                pass
        finally:
            s_.close()
    else:
        prt, src = probe_port(HTTP_PORT), src or ("0.0.0.0" if fam == socket.AF_INET else "::")  # pinned to this family
        resp = _http_ann(url, src, thash, pid, 0, prt, "started")  # a failure reason or a non-200 raises
        ms = int((time() - t0) * 1000)
        if "peers" not in resp and "peers6" not in resp:
            raise RuntimeError("not a tracker's answer")
        try:
            _http_ann(url, src, thash, pid, 0, prt, "stopped")
        except Exception:
            pass
    check_peer_count(resp)  # as for an answer here: a crowd for a random torrent is made up
    return resp, ms


def _first_genuine(url, sources):
    """The first genuine answer from any of sources [(family, src, where)], all tried at once (a tracker that's dead
    everywhere costs one timeout, not one per exit and family): (response, ms, where), or None."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    if not sources:
        return None
    pool = ThreadPoolExecutor(max_workers=len(sources))
    try:
        jobs = {pool.submit(_genuine, url, fam, src): where for fam, src, where in sources}
        for job in as_completed(jobs):
            try:
                resp, ms = job.result()
            except Exception:
                continue  # no genuine answer that way
            return resp, ms, jobs[job]
        return None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)  # the rest end on their own timeouts


def announce_via_exits(url):
    """For a tracker that doesn't answer this server (it blocks it, or the route from here is broken): does it work for our
    test clients abroad? A genuine announce answer through any VPN exit, on any IP family it has (one whose IPv4 is dead
    everywhere and whose IPv6 only answers abroad counts): (response, ms, where), or None."""
    srcs = [(fam, e[key], _lbl(e, name)) for name, e in (_exits() or {}).items() for fam, key in _families(url) if e.get(key)]
    return _first_genuine(url, srcs)


def answers_here(url):
    """A genuine announce answer to this server, on any IP family the tracker has (the retry after a failed check)."""
    return _first_genuine(url, [(fam, None, "here") for fam, _ in _families(url)]) is not None


def peer_probe_family(url, fam_name):
    """The peer test over one given family ('v4'/'v6'): client A first registers from this server on that family, then
    the usual test runs. The main check's own probe state is left as it was. None if it can't be run (n/a)."""
    from urllib.parse import urlparse as _up
    fam = socket.AF_INET6 if fam_name == "v6" else socket.AF_INET
    p = _up(url)
    saved = (getattr(rtt, "probe", None), getattr(rtt, "probe_extra", None))
    try:
        rtt.family_extra = None
        if p.scheme == "udp":
            sa = ordered_addrs(p.hostname, p.port, fam)[0][4]
            thash, pid = test_info_hash(), generate_peer_id()
            s_, ann = _udp_session(fam, sa, None)
            try:
                ann(pid, 0, probe_port(0x76FD), 2, thash)
            finally:
                s_.close()
            rtt.probe = ("udp", thash, fam, sa, pid)
            ok = peer_probe()
        else:
            rtt.probe = ("http", test_info_hash(), url, None, generate_peer_id())
            ok = peer_probe(only_family=fam)
        rtt.family_extra = dict(getattr(rtt, "probe_extra", None) or {})  # what this family's test saw (nat_ip...)
        return ok
    except Exception:
        return None
    finally:
        rtt.probe, rtt.probe_extra = saved


def family_probe(url):
    """Dual-stack test. A family only counts as dead if NO vantage point gets an answer on it:
    the VPS (twice) and then every VPN exit. One lossy path can't fake a dead family.
    Returns {"v4": bool, "v6": bool} for the published families only."""
    from urllib.parse import urlparse as _up
    p = _up(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    res = {}
    for fam, name, wild in ((socket.AF_INET, "v4", "0.0.0.0"), (socket.AF_INET6, "v6", "::")):
        try:
            addrs = [r[4] for r in ordered_addrs(p.hostname, port, fam, socket.SOCK_DGRAM if p.scheme == "udp" else socket.SOCK_STREAM)]
        except OSError:
            continue
        if not addrs:
            continue
        srcs = [None, None] + list(dict.fromkeys(_probe_srcs(fam)))
        ok = False
        for i, src in enumerate(srcs):
            try:
                if p.scheme == "udp":
                    # from this server every published address is tried (a family is dead only if none answers, and
                    # each address's result is noted); from the VPN exits, the best one
                    answered = False
                    for a_ in (addrs if src is None else addrs[:1]):
                        try:
                            s_, an = _udp_session(fam, a_, src)
                            try:
                                an(generate_peer_id(), 1, probe_port(0x76FF), 0, test_info_hash())  # a random port, like every test
                            finally:
                                s_.close()
                            answered = True
                        except Exception:
                            if src is None:
                                addr_record(p.hostname, port, a_[0], False)
                            continue
                        if src is None:
                            addr_record(p.hostname, port, a_[0], True)
                        break
                    if not answered:
                        raise RuntimeError("no published address answered")
                else:
                    ss = requests.Session()
                    ad = _SrcAdapter(src or wild)
                    ss.mount("http://", ad)
                    ss.mount("https://", ad)
                    new_client()
                    pid = generate_peer_id()
                    q = {"info_hash": test_info_hash(), "peer_id": pid, "port": probe_port(0x76FF), "uploaded": 0,
                         "downloaded": 0, "left": 1, "compact": 1, **client_args(pid)}
                    r = ss.get(url + "?" + urlencode(q), headers=headers(), timeout=6, allow_redirects=False)
                    parse_http_tracker_response(r.content[:65536])
                ok = True
                break
            except Exception:
                if i == 0:
                    __import__("time").sleep(1)
        res[name] = ok
    return res


ADDR_SWEEP_MAX = 8  # addresses per family asked by addr_sweep (a round-robin pool of dozens isn't one tracker's records)
ADDR_SWEEP_FRESH = 300  # an address that answered this long ago or less (in this check) isn't asked again


def addr_sweep(url):
    """Ask each published address once, from this server, when there are 2+, and note whether it answered. The checks
    try known-good addresses first, so a dead record would otherwise never be tried again (or found at all); an address
    that doesn't answer while another does makes the tracker Up/Broken."""
    from urllib.parse import urlparse as _up
    p = _up(url)
    udp = p.scheme == "udp"
    port = p.port or (443 if p.scheme == "https" else 80)
    try:
        rows = ordered_addrs(p.hostname, port, 0, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM)
    except OSError:
        return
    rows = [r for r in rows if ip_is_public(r[4][0])]
    if len(rows) < 2:
        return  # one address: the check itself covers it
    published = {r[4][0] for r in rows}
    h = ADDR_HEALTH.get(_addr_key(p.hostname, port)) or {}
    for fam in (socket.AF_INET, socket.AF_INET6):
        for r in [r for r in rows if r[0] == fam][:ADDR_SWEEP_MAX]:
            ip = r[4][0]
            if time() - int((h.get(ip) or {}).get("ok") or 0) <= ADDR_SWEEP_FRESH:
                continue
            ok = False
            try:
                if udp:
                    s_, an = _udp_session(fam, r[4], None)
                    try:
                        an(generate_peer_id(), 1, probe_port(0x76FF), 0, test_info_hash())
                    finally:
                        s_.close()
                else:
                    _conn.track, _conn.pin = False, ip
                    try:
                        _announce_http_once(url)
                    finally:
                        _conn.pin = None
                ok = True
            except Exception:
                pass
            addr_record(p.hostname, port, ip, ok, published)


# ---- latency by region: handshake via each VPN exit minus that tunnel's own round trip ----
_EXITS = [0.0, {}]
_TUN_RTT: dict = {}


def _exits():
    if time() - _EXITS[0] > 60:
        try:
            with open("data/exits.json") as f:
                _EXITS[1] = __import__("json").load(f)
        except Exception:
            _EXITS[1] = {}
        _EXITS[0] = time()
    return _EXITS[1]


def _tunnel_rtt(src, fam):
    """Round trip VPS <-> AirVPN server: DNS queries to the in-tunnel resolver, median of 3, cached 60 s."""
    k = (src, fam)
    c = _TUN_RTT.get(k)
    if c and time() - c[0] < 60:
        return c[1]
    gw = "10.128.0.1" if fam == socket.AF_INET else "fd7d:76ee:e68f:a993::1"
    q = urandom(2) + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x06airvpn\x03org\x00\x00\x01\x00\x01"
    samples = []
    for _ in range(3):
        s = socket.socket(fam, socket.SOCK_DGRAM)
        s.settimeout(2)
        try:
            s.bind((src, 0))
            t0 = time()
            s.sendto(q, (gw, 53))
            s.recv(512)
            samples.append((time() - t0) * 1000)
        except OSError:
            pass
        finally:
            s.close()
    v = sorted(samples)[len(samples) // 2] if samples else None
    if v is not None:  # never cache a failure
        _TUN_RTT[k] = (time(), v)
    return v


def _rtt_via(url, fam, src):
    p = urlparse(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    addr = ordered_addrs(p.hostname, port, fam, socket.SOCK_DGRAM if p.scheme == "udp" else socket.SOCK_STREAM)[0][4]
    require_public(addr)
    if p.scheme == "udp":
        s = socket.socket(fam, socket.SOCK_DGRAM)
        s.settimeout(3)
        try:
            if src:
                s.bind((src, 0))
            s.connect(addr)
            best = None
            s.settimeout(2)
            for _ in range(3):  # a lost sample is skipped, not fatal
                try:
                    req, tid = udp_create_binary_connection_request()
                    t0 = time()
                    s.sendall(req)
                    buf = s.recv(2048)
                    ms = (time() - t0) * 1000
                    udp_parse_connection_response(buf, tid)
                    best = ms if best is None else min(best, ms)
                    if best is not None and _ >= 1:
                        break
                except (OSError, RuntimeError):
                    continue
            return best
        finally:
            s.close()
    return _http_rtt(url, p, addr, src)


def _http_rtt(url, p, addr, src):
    """HTTP(S) announce round trip with TCP and TLS set up *before* the clock starts: one request/response,
    no handshakes, whether or not the server keeps connections alive. Best of 2 samples, like UDP."""
    import ssl
    new_client()
    pid = generate_peer_id()
    q = urlencode({"info_hash": test_info_hash(), "peer_id": pid, "port": probe_port(0x76FF), "uploaded": 0,
                   "downloaded": 0, "left": 1, "compact": 1, **client_args(pid)})
    host = p.hostname if not p.port else f"{p.hostname}:{p.port}"
    ua = headers().get("User-Agent", "newTrackon")
    req = (f"GET {p.path or '/'}?{q} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {ua}\r\n"
           f"Accept: */*\r\nConnection: close\r\n\r\n").encode()
    best = None
    for _ in range(2):
        s = socket.socket(addr and (socket.AF_INET6 if len(addr) == 4 else socket.AF_INET), socket.SOCK_STREAM)
        s.settimeout(6)
        try:
            if src:
                s.bind((src, 0))
            s.connect(addr)
            if p.scheme == "https":
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                s = ctx.wrap_socket(s, server_hostname=p.hostname)
            t0 = time()
            s.sendall(req)
            first = s.recv(1)
            if not first:
                continue
            ms = (time() - t0) * 1000
            buf = first  # only a genuine tracker answer counts: HTTP 200 + bencoded body (not a CDN error page)
            while b"\r\n\r\n" not in buf and len(buf) < 16384:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            head, _, body = buf.partition(b"\r\n\r\n")
            if not head.startswith(b"HTTP/") or b" 200" not in head.split(b"\r\n", 1)[0]:
                continue
            if not body:
                body = s.recv(256)
            if b"chunked" in head.lower() and b"\r\n" in body:
                body = body.split(b"\r\n", 1)[1]
            if not body.lstrip().startswith(b"d"):
                continue
            best = ms if best is None else min(best, ms)
        except OSError:
            continue
        finally:
            s.close()
    return best


def _lbl(e, name):
    """'Region: City' for a VPN exit, e.g. 'Europe: Alblasserdam'."""
    city = (e.get("location") or e.get("server") or name).split(",")[0].strip()
    return f"{e['region']}: {city}" if e.get("region") else city


def region_latency(url, fams=None):
    """{exit city: ms} - the tracker's latency as seen from each AirVPN exit location (estimate, +-10-20 ms)."""
    from concurrent.futures import ThreadPoolExecutor
    ex = _exits()
    if not ex:
        return {}
    fam = socket.AF_INET if (not fams or fams.get("v4")) else socket.AF_INET6
    # then the other published family: an address that only answers some places (ibksturm's IPv4 answered only from
    # Europe) mustn't leave the other regions unmeasured, and the latency penalty with them
    other = socket.AF_INET6 if fam == socket.AF_INET else socket.AF_INET
    fam_order = [fam] + ([other] if fams and ("v6" if other == socket.AF_INET6 else "v4") in fams else [])
    try:  # is the tracker this very server? (local addresses skip the VPN routing and answer over loopback)
        _ip = socket.getaddrinfo(urlparse(url).hostname, None, fam)[0][4][0]
        _t = socket.socket(fam, socket.SOCK_DGRAM)
        try:
            _t.bind((_ip, 0))
            is_self = True
        finally:
            _t.close()
    except OSError:
        is_self = False

    def one(item):
        name, e = item
        src = e.get("src4" if fam == socket.AF_INET else "src6")
        if is_self:  # the tracker is this server: from that city the round trip is just the tunnel leg
            if not src:
                return None
            tun = _tunnel_rtt(src, fam)
            return (_lbl(e, name), max(1, int(round(tun)))) if tun else None
        for f in fam_order:
            src = e.get("src4" if f == socket.AF_INET else "src6")
            if not src:
                continue
            try:
                tr = None
                for _ in range(2):  # one retry: a single lost packet shouldn't lose the city
                    try:
                        tr = _rtt_via(url, f, src)
                    except Exception:
                        tr = None
                    if tr is not None:
                        break
                tun = _tunnel_rtt(src, f) if tr is not None else None
                if tr is None or tun is None:
                    continue
                return _lbl(e, name), max(1, int(round(tr - tun)))
            except Exception:
                continue
        return None

    out = {}
    try:  # this server, measured the same way, so every city in the tooltip is comparable
        # self-hosted tracker: loopback means nothing, so count Oceania as a typical NZ user's trip to Wellington
        own = 20 if is_self else None
        for f in ([] if is_self else fam_order):
            try:
                own = _rtt_via(url, f, None)
            except Exception:
                own = None
            if own is not None:
                break
        if own is not None:
            out["Oceania: Wellington"] = max(1, int(round(own)))
    except Exception:
        pass
    with ThreadPoolExecutor(max(1, len(ex))) as pool:
        out.update(r for r in pool.map(one, ex.items()) if r)
    return out
