import random
import pprint
import re
import socket
import sys
from collections import deque
from http.client import HTTPResponse
from ipaddress import IPv4Address, IPv6Address, ip_address
from logging import getLogger
from time import sleep, time
from typing import cast
from urllib import parse, request

from newtrackon import persistence, scraper
from newtrackon.persistence import HistoryData
from newtrackon.utils import format_time

logger = getLogger("newtrackon")

HISTORIC_SLOTS = 1440  # historic keeps one up/down value per 30-minute slot: 30 days
IP_API_TIMEOUT = 10  # s for an ip-api.com lookup (see Tracker.ip_api)

max_downtime: int = 47304000  # 1.5 years
IP_HISTORY_WINDOW: int = 48 * 3600  # 48 hours in seconds


class _NtOurDNS(RuntimeError):
    """Our resolver gave a private address for a name that public DNS resolves to a public one: our fault."""


class Tracker:
    url: str
    host: str
    ips: list[str] | None
    latency: int | None
    last_checked: int
    interval: int
    status: int
    uptime: float
    countries: list[str] | None
    country_codes: list[str] | None
    networks: list[str] | None
    historic: deque[int]
    recent_ips: dict[str, int]
    added: int
    last_downtime: int
    last_uptime: int
    to_be_deleted: bool
    status_epoch: int | None
    status_readable: str | None

    def __init__(
        self,
        url: str,
        host: str,
        ips: list[str] | None,
        latency: int | None,
        last_checked: int,
        interval: int,
        status: int,
        uptime: float,
        countries: list[str] | None,
        country_codes: list[str] | None,
        networks: list[str] | None,
        historic: deque[int],
        added: int,
        last_downtime: int,
        last_uptime: int,
        recent_ips: dict[str, int] | None = None,
    ) -> None:
        self.url = url
        self.host = host
        self.ips = ips
        self.latency = latency
        self.last_checked = last_checked
        self.interval = interval if (interval == 900 or (interval % 1800 == 0 and 1800 <= interval <= 14400)) else 1800
        self.status = status
        self.uptime = uptime
        self.countries = countries
        self.country_codes = country_codes
        self.networks = networks
        self.historic = historic
        self.recent_ips = recent_ips if recent_ips is not None else {}
        self.added = added
        self.last_downtime = last_downtime
        self.last_uptime = last_uptime
        self.to_be_deleted = False
        self.status_epoch = None
        self.status_readable = None
        self.peer_ok = None

    @classmethod
    def from_url(cls, url: str) -> Tracker:
        # Parse the URL to get hostname first (validate_url will normalize it)
        parsed = parse.urlparse(url)
        hostname = parsed.hostname
        if not hostname:
            raise RuntimeError("Invalid URL: cannot extract hostname")

        tracker = cls(
            url=url,
            host=hostname,
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,  # Default interval (3 hours)
            status=0,
            uptime=0.0,
            countries=[],
            country_codes=[],
            networks=[],
            historic=deque(maxlen=HISTORIC_SLOTS),
            added=int(time()),
            last_downtime=0,
            last_uptime=0,
        )
        tracker.validate_url()
        logger.info("Preprocessing %s", url)
        # Update host from the validated/normalized URL
        tracker.host = parse.urlparse(tracker.url).hostname or hostname
        tracker.update_ips()
        tracker.refresh_recent_ips()
        return tracker

    def update_status(self) -> None:
        try:
            now = int(time())
            # its last answer anywhere: one reinstated from our test clients abroad has never answered this server
            if _last_answer(self) < (now - max_downtime):
                self.to_be_deleted = True
                raise RuntimeError("Tracker unresponsive for too long, removed")

            before = self.url
            self.update_scheme_from_bep_34()
            if self.url != before:  # its DNS (BEP 34) moved it to another protocol or port: its records follow it
                logger.info("%s moved to %s by its BEP 34 records", before, self.url)
                _nt_migrate_url(before, self.url)
                _protocol_reset(self.url)
            try:
                self.update_ips()
            finally:
                # Expire IP history even when DNS resolution fails.
                self.refresh_recent_ips()
        except RuntimeError as reason:
            if not _monitor_online():  # our own outage, not the tracker's: record nothing, retry soon
                self.to_be_deleted = False
                self._offline_skip()
                return
            if isinstance(reason, _NtOurDNS) and _NT_SKIPS.get(self.url, 0) < 6:
                # our resolver gave a private address where public DNS gives a public one: our fault, not counted (at
                # most 6 times in a row, like other local faults, so a lasting fault is recorded in the end)
                _NT_SKIPS[self.url] = _NT_SKIPS.get(self.url, 0) + 1
                logger.warning("%s LOCAL FAULT (dns): %s - not counted", self.url, reason)
                self._offline_skip()
                return
            _NT_SKIPS.pop(self.url, None) if isinstance(reason, _NtOurDNS) else None
            if _nt_local_fault(self, reason):  # works from elsewhere: our fault, not the tracker's
                self.to_be_deleted = False
                self._offline_skip()
                return
            self._last_err = str(reason)
            self.clear_tracker(reason=str(reason))
            self._emit_events()
            return

        self.update_ipapi_data()
        self._prev_checked = self.last_checked
        self.last_checked = int(time())
        pp = pprint.PrettyPrinter(width=999999, compact=True)
        t1 = time()
        scraper.rtt.ms = None
        scraper.rtt.probe = None
        scraper.rtt.probe_extra = None
        try:
            if parse.urlparse(self.url).scheme == "udp":
                response, _ = scraper.announce_udp(self.url)
            else:
                response = scraper.announce_http(self.url)

            # it answered: from here on it's our own bookkeeping. A bug in it is logged and the check still counts as an
            # answer (it used to be caught below as the tracker failing, and a save racing another thread was one)
            try:
                interval = response.get("interval")
                _ann_iv_set(self.url, interval if isinstance(interval, int) else None)
                _warn_set(self.url, response.get("warning message"))
                _closed_seen(self.url, response.get("warning message"))
                if isinstance(interval, int):
                    pass  # interval is set adaptively in is_up()/is_down()
                pretty_data = scraper.redact_origin(pp.pformat(response))
                debug: HistoryData = {
                    "url": self.url,
                    "ip": next(iter(self.ips)) if self.ips else "",
                    "time": int(t1),
                    "info": pretty_data,
                    "status": 1,
                }
                persistence.raw_data.appendleft(debug)
                self.latency = scraper.rtt.ms if getattr(scraper.rtt, "ms", None) is not None else int((time() - t1) * 1000)
                self.latency = _nt_region_avg(self.url) or self.latency
                self.peer_ok = scraper.peer_probe(cid=time() - CID_T.get(self.url, 0) >= CID_EVERY)
                PEER_OK[self.url] = self.peer_ok
                _ex = getattr(scraper.rtt, "probe_extra", None) or {}
                FAKE_N[self.url] = _ex.get("foreign")
                INFLATED[self.url] = _ex.get("inflated")
                STALE[self.url] = _ex.get("stale")
                if _ex.get("cid_ok") is not None:  # tested this time: otherwise the last day's result stands
                    CID_OK[self.url], CID_T[self.url] = _ex["cid_ok"], int(time())
                if self.url.startswith("http") and time() - AMP_T.get(self.url, 0) >= AMP_EVERY:
                    _amp = scraper.amp_hash_test(self.url)
                    if _amp is not None:  # no verdict: asked again next check; otherwise the last day's result stands
                        AMP_OK[self.url], AMP_T[self.url] = _amp, int(time())
                        if _amp is False:
                            logger.info("%s AMPERSAND HASH REFUSED: rejects info hashes holding byte 0x26 (about 1 in 13 torrents)", self.url)
                _fr = scraper.family_probe(self.url)
                _df = next((k for k, v in _fr.items() if not v), None) if len(_fr) == 2 and sum(_fr.values()) == 1 else None
                _fam_set(self.url, _df, _fr)
                try:
                    scraper.addr_sweep(self.url)
                except Exception:
                    logger.exception("address sweep for %s", self.url)
                try:
                    _region_set(self.url, scraper.region_latency(self.url, _fr))
                except Exception:
                    pass
                if _df:
                    logger.info("%s DEAD FAMILY: published %s address does not answer", self.url, _df)
                _probe_save()
                debug["flags"] = {"peer_ok": self.peer_ok, "fake": _ex.get("foreign"), "fake3": FAKE_FAILS.get(self.url, 0) >= PEER_FAIL_LIMIT, "peer3": PEER_FAILS.get(self.url, 0) >= PEER_FAIL_LIMIT, "inflated": _ex.get("inflated"), "stale": _ex.get("stale"), "cid_ok": CID_OK.get(self.url), "amp_ok": AMP_OK.get(self.url)}
                if _ex.get("stale"):
                    logger.info("%s STALE PEERS: still hands out a peer after it sent stopped", self.url)
                if _ex.get("cid_ok") is False:
                    logger.info("%s CONNID NOT ENFORCED: accepted an announce with a made-up connection ID", self.url)
                if _ex.get("foreign") is not None:
                    _fake_hist_add(self.url, _ex["foreign"] > 0)
                    if _ex["foreign"]:
                        logger.info("%s FAKE PEERS: %d fake peer(s) on a random hash", self.url, _ex["foreign"])
                if _ex.get("inflated"):
                    logger.info("%s INFLATED COUNTS: %s seeders / %s leechers on a random hash", self.url, *_ex["inflated"])
                if self.peer_ok is not None:
                    _split_add(self.url, _ex.get("split"))
                if self.peer_ok is True:
                    _peer_hist_add(self.url, True, _ex.get("fam"))
                elif self.peer_ok is False:
                    _peer_hist_add(self.url, False, _ex.get("fam"))
                if self.peer_ok is not None:
                    _nat_seen_set(self.url, _ex.get("fam"), _ex.get("nat_ip"))
                    _peer_seen_set(self.url, _ex.get("fam"), _ex.get("seen"), self.peer_ok)
                # a test that couldn't run because the VPN exits got no answer is a limit of the test, not the tracker's fault:
                # it doesn't count towards the 7-day "never conclusive" rule
                _peer_conclusive(self.url, "exit_blocked" if (self.peer_ok is None and _ex.get("exit_blocked")) else self.peer_ok)
                # the other published family gets its own peer test, so one family's result can't stand for both
                _main = _ex.get("fam")
                _other = {"v4": "v6", "v6": "v4"}.get(_main)
                if _other and len(_fr) == 2 and _fr.get(_other):
                    _ok2 = scraper.peer_probe_family(self.url, _other)
                    if _ok2 is not None:
                        _split_add(self.url, (getattr(scraper.rtt, "family_extra", None) or {}).get("split"))
                        _peer_hist_add(self.url, _ok2, _other)
                        _fx = getattr(scraper.rtt, "family_extra", None) or {}
                        _nat_seen_set(self.url, _other, _fx.get("nat_ip"))
                        _peer_seen_set(self.url, _other, _fx.get("seen"), _ok2)
                else:
                    _ok2 = None
                # once a day, on a family that just passed the instant peer test: the delayed one (watch-only)
                try:
                    if not (self.peer_ok is True and _delayed_maybe_start(self.url, _main)) and _ok2 is True:
                        _delayed_maybe_start(self.url, _other)
                except Exception:
                    logger.exception("delayed peer test failed to start for %s", self.url)
                logger.info("%s peer test: %s%s", self.url, {True: "PASS", False: "FAIL", None: "n/a"}[self.peer_ok], " (inconclusive: only a same-IP client was answered, and the peer outlives stopped)" if _ex.get("inconclusive") else "")
            except Exception:
                logger.exception("%s: our own bookkeeping after its answer failed (the check still counts as up)", self.url)
            self.is_up()
            _FAILSTREAK[0] = 0  # a success: not an outage
            logger.info("%s status is UP", self.url)
        except RuntimeError as e:
            if not _monitor_online():  # our own outage, not the tracker's: record nothing, retry soon
                self._offline_skip()
                return
            if _nt_local_fault(self, e):  # works from elsewhere: our fault, not the tracker's
                self._offline_skip()
                return
            self._last_err = str(e) + (" - answers from other regions" if getattr(self, "_nt_partial", False) else "")
            logger.info("%s status is DOWN. Cause: %s", self.url, e)
            self.peer_ok = None
            PEER_OK.pop(self.url, None)
            FAKE_N.pop(self.url, None)
            INFLATED.pop(self.url, None)
            STALE.pop(self.url, None)
            # CID_OK stays: whether it enforces the connection ID is its software's, not this check's (retested daily)
            if getattr(self, "_nt_partial", False):
                self._abroad_peer_test()
            _probe_save()
            debug_down: HistoryData = {
                "url": self.url,
                "ip": next(iter(self.ips)) if self.ips else "",
                "time": int(t1),
                "info": str(e),
                "status": 0,
            }
            persistence.raw_data.appendleft(debug_down)
            _nt_down_why_set(self.url, e)
            if _nt_down_label(str(e)) == "Rejected":  # its own error message: it may say it's private or whitelist-only
                _closed_seen(self.url, str(e))
            self.is_down()
        if self.uptime == 0:
            pass  # interval is set in is_up()/is_down()
        self.update_uptime()
        self._emit_events()

    def _abroad_peer_test(self) -> None:
        """It answers our test clients abroad but not this server: its peer test runs between two of them, and the result
        is recorded like any other, so the Up/Bad rules apply to it as to every tracker (it stays listed while it works)."""
        try:
            ok = scraper.peer_probe_exits(self.url)
            ex = getattr(scraper.rtt, "probe_extra", None) or {}
            self.peer_ok = ok
            PEER_OK[self.url] = ok
            FAKE_N[self.url] = ex.get("foreign")
            INFLATED[self.url] = ex.get("inflated")
            if ex.get("foreign") is not None:
                _fake_hist_add(self.url, ex["foreign"] > 0)
            if ok is not None:
                _split_add(self.url, ex.get("split"))
                _peer_hist_add(self.url, ok, ex.get("fam"))
                _nat_seen_set(self.url, ex.get("fam"), ex.get("nat_ip"))
                _peer_seen_set(self.url, ex.get("fam"), ex.get("seen"), ok)
            _peer_conclusive(self.url, "exit_blocked" if (ok is None and ex.get("exit_blocked")) else ok)
            logger.info("%s peer test from our test clients abroad: %s", self.url, {True: "PASS", False: "FAIL", None: "n/a"}[ok])
        except Exception:
            logger.exception("%s: peer test from abroad failed", self.url)

    def update_scheme_from_bep_34(self) -> None:
        valid_bep_34, bep_34_info = scraper.get_bep_34(self.host)
        if not valid_bep_34:  # No valid BEP34, attempting existing URL
            return
        if not bep_34_info:
            logger.info("Hostname denies connection via BEP34, removing tracker %s", self.url)
            _nt_removal_why(self.url, "its own DNS records (BEP 34) say it doesn't accept connections", "closed")
            self.to_be_deleted = True
            raise RuntimeError("Host denied connection according to BEP34, removed")

        logger.info(
            "Tracker %s sets protocol and port preferences from BEP34: %s",
            self.url,
            bep_34_info,
        )
        parsed_url = parse.urlparse(self.url)
        first_bep_34_protocol, first_bep_34_port = bep_34_info[0]

        if first_bep_34_protocol == "udp":
            if parsed_url.scheme == "udp" and parsed_url.port == first_bep_34_port:
                return
            self.url = parsed_url._replace(
                scheme="udp",
                netloc=f"{parsed_url.hostname}:{first_bep_34_port}",
            ).geturl()
            return

        if first_bep_34_protocol == "tcp":
            if parsed_url.scheme in ("http", "https"):
                if parsed_url.port == first_bep_34_port:
                    return
                self.url = parsed_url._replace(
                    netloc=f"{parsed_url.hostname}:{first_bep_34_port}",
                ).geturl()
                return

            # Switching from UDP to TCP: probe HTTPS then HTTP to find correct scheme
            candidate_url = parsed_url._replace(netloc=f"{parsed_url.hostname}:{first_bep_34_port}")
            failover_ip = next(iter(self.ips), "") if self.ips else ""
            http_result = scraper.attempt_https_http(failover_ip, candidate_url, log_to_submitted=False)
            if http_result is not None:
                self.url = http_result.url

    def clear_tracker(self, reason: str) -> None:
        self.countries, self.networks, self.country_codes = None, None, None
        self.latency = None
        self._prev_checked = self.last_checked
        self.last_checked = int(time())
        _nt_down_why_set(self.url, reason)
        self.is_down()
        self.update_uptime()
        if self.uptime == 0:
            pass  # interval is set in is_up()/is_down()
        debug: HistoryData = {
            "url": self.url,
            "ip": "",
            "time": int(time()),
            "status": 0,
            "info": reason,
        }
        persistence.raw_data.appendleft(debug)

    def validate_url(self) -> None:
        uchars = re.compile(r"^[a-zA-Z0-9_\-\./:]+$")
        url = parse.urlparse(self.url)
        if url.scheme not in ["udp", "http", "https"]:
            raise RuntimeError("Tracker URLs have to start with 'udp://', 'http://' or 'https://'")
        netloc = url.netloc
        assert isinstance(netloc, str)
        if uchars.match(netloc):
            url = url._replace(path="/announce")
            new_url = url.geturl()
            assert isinstance(new_url, str)
            self.url = new_url
        else:
            raise RuntimeError("Invalid announce URL")

    def update_uptime(self) -> None:
        # Recency-weighted availability * recency-weighted stability.
        # historic appends newest at the right.
        # Half-life 336 slots (7 days of 30-minute slots).
        # One maintenance outage = two flips = tiny penalty.
        # Constant flapping = flip_rate ~1 = reliability collapses.
        n = len(self.historic)
        if n == 0:
            self.uptime = 0.0
            return
        availability, stability = _nt_avail_stab(self.historic)
        self.uptime = availability * stability * 100.0
        # new trackers earn a top score: the ceiling rises from 80 to 100 over the first 7 days (336 slots) of history
        self.uptime = min(self.uptime, 80.0 + 20.0 * min(1.0, n / 336.0))
        self._nt_uncapped = self.uptime  # the penalties come off this, then the cap (_nt_uu): user's call 2026-10-18
        cap = _quality_cap(self)
        if cap is not None:
            self.uptime = min(self.uptime, cap)
        if getattr(self, "_nt_no_removal", False):
            return  # being accepted (ingest): no removal or ban before its first real check
        # Evict trackers that are dead, or too flaky to be of use as measured from Wellington:
        #   - listed 3+ days, AND
        #   - no successful check in 5 days, OR (144+ checks, i.e. 3+ days, and availability x stability under 15%:
        #     answers too rarely or drops out too often to be of use; peer/latency penalties are not counted here).
        # Milder flappers stay listed (orange) so users can see them. Auto-bans expire after 30 days (see ingest.py).
        now_ts = int(time())
        # Private or whitelist-only: its own replies said so CLOSED_LIMIT checks in a row, and it fails the peer test (or is
        # down). It can never work as a public tracker: removed and banned like any other removal, whatever its age.
        # "still failing" for a removal also needs its latest test to show the same fault: on its last 6 alone, a tracker
        # fixed a check or two before its 5 days were up was removed on the failures from before the fix, and one that had
        # stopped handing out fake peers was removed for fake peers when its latest test failed for another reason
        tested = self.status == 1 or _answers_elsewhere_now(self)  # its peer test ran this check (from here or abroad)
        nopeers_now = PEER_FAILS.get(self.url, 0) >= PEER_FAIL_LIMIT and tested and (
            PEER_OK.get(self.url) is False or (PEER_OK.get(self.url) is None and _peer_na_failing(self.url, now_ts)))
        fake_now = FAKE_FAILS.get(self.url, 0) >= PEER_FAIL_LIMIT and tested and bool(FAKE_N.get(self.url))
        cl = CLOSED.get(self.url) or {}
        if cl.get("n", 0) >= CLOSED_LIMIT and ((self.status == 0 and not _answers_elsewhere_now(self)) or nopeers_now):
            _nt_removal_why(self.url, cl["why"], "closed")
            logger.info("Evicting %s (%s, %d checks in a row)", self.url, cl["why"], cl["n"])
            self.to_be_deleted = True
            self._nt_ban()
            return
        # Up/Bad (no peers or fake peers, not a dead address) for UPBAD_DAYS in a row, and still failing now: fixed or gone.
        ub = _nt_upbad_days(self.url, now_ts)
        fake = fake_now
        failing = fake_now or nopeers_now
        share = _nt_bad_share(self.url, now_ts) if ub is not None else 0.0
        listed_days = (now_ts - int(self.added or now_ts)) / 86400.0
        why = None
        if not _peer_rule_applies(self.url):
            ub = None  # paused for HTTP(S): see HTTP_PEER_TEST_TRUSTED
        if ub is not None and failing and ub >= UPBAD_DAYS:
            why = _upbad_reason(self.url, fake, "for %d days" % int(ub))
        elif ub is not None and failing and share >= BAD_SHARE and listed_days >= BAD_SHARE_DAYS:
            why = _upbad_reason(self.url, fake, "%d%% of the last %d days" % (round(100 * share), BAD_SHARE_DAYS))
        if why:
            _nt_removal_why(self.url, why, "upbad")
            logger.info("Evicting %s (Up/Bad: %.1f days in a row, %.0f%% of the last week)", self.url, ub, 100 * share)
            self.to_be_deleted = True
            self._nt_ban()
            return
        # down or Up/Bad for REMOVE_DAYS in one stretch, however it's split between the two, and still not working now
        ud = _nt_useless_days(self.url, now_ts)
        listed = (now_ts - int(self.added or now_ts)) / 86400.0
        if ud is not None and self.status != 0 and not _peer_rule_applies(self.url):
            ud = None  # answering but failing the (paused) HTTP peer test: not counted as "not working"
        # down now, from everywhere: answering our test clients abroad isn't "not working" (the stored state is from the
        # check before, so it can still say Up/Bad at the first such check)
        down_now = self.status == 0 and not _answers_elsewhere_now(self)
        if ud is not None and ud >= REMOVE_DAYS and listed >= 3 and (down_now or failing):
            _nt_removal_why(self.url, _useless_reason(self, ud), "not_working")
            logger.info("Evicting %s (down or Up/Bad for %.1f days)", self.url, ud)
            self.to_be_deleted = True
            self._nt_ban()
            return
        # Up/Junk or Up/Broken (any kind) for JUNK_DAYS in a row, and still one of them now: one rule for all of them. (Before
        # 2026-10-12 a split swarm or one family not sharing peers was removed only if a latency penalty also put its capped
        # score under 50, and then as "Up/Junk".) Junk is the score the status rule uses: after latency, before interval points.
        jd = _nt_junk_days(self.url, now_ts)
        if jd is not None and jd >= JUNK_DAYS:
            now_fault = _junk_broken_now(self)
            if now_fault:
                _nt_removal_why(self.url, "Up/Junk or Up/Broken for %d days in a row; now %s" % (int(jd), now_fault), "junk")
                logger.info("Evicting %s (Up/Junk or Up/Broken for %.1f days)", self.url, jd)
                self.to_be_deleted = True
                self._nt_ban()
                return
        age_days = (now_ts - int(self.added or now_ts)) / 86400.0
        dead_days = (now_ts - _last_answer(self)) / 86400.0  # an answer to our test clients abroad counts (it stays)
        # a reinstated tracker gets its last week back but, like a new one, 3 days before the 15% rule judges it: judged at
        # once on the week that got it removed, a fixed tracker went again at its first check (with a 90-day ban)
        back = REINSTATED.get(self.url)
        if back and now_ts - int(back) < 3 * 86400:
            age_days = min(age_days, (now_ts - int(back)) / 86400.0)
        # for removal an answer to our test clients abroad counts in full (it stays: user's call); the score keeps it at half
        rav, rst = _nt_avail_stab([1 if float(x) > 0 else 0 for x in self.historic]) if any(0 < float(x) < 1 for x in self.historic) else (availability, stability)
        if age_days >= 3 and (dead_days >= REMOVE_DAYS or (n >= 144 and rav * rst < 0.15)):
            # the event, the removed page and the ban list say which of the two it was
            _dw = _DOWN_WORDS.get(_nt_down_label(DOWN_WHY.get(self.url)))
            if dead_days >= REMOVE_DAYS:
                _nt_removal_why(self.url, "no answer for %d days%s" % (int(dead_days), " (%s)" % _dw if _dw else ""), "dead")
            else:
                _nt_removal_why(self.url, "too unreliable: %.0f%% once dropouts are counted (under 15%%)" % (100.0 * rav * rst), "unreliable")
            logger.info(
                "Evicting %s (score=%.2f%%, availability=%.1f%%, no success for %.1f days, samples=%s, age_days=%.1f)",
                self.url,
                self.uptime,
                availability * 100.0,
                dead_days,
                n,
                age_days,
            )
            self.to_be_deleted = True
            self._nt_ban()

    def _nt_ban(self) -> None:
        """Ban the host (data/denylist.txt): 30 days the first time it's removed, 90 the second, for good after that.
        A fresh entry unless it already has an active ban."""
        try:
            host = (self.host or "").strip().lower()
            if not host or _nt_banned(host):
                return
            r = REMOVED.get(host)
            prior = _nt_removals(r) if r else 0  # removals before this one
            # earlier removals of other names on the same server count too, so a new name doesn't start the ladder again;
            # but only once that name's ban had run out when this one was listed: a sister tracker listed alongside it
            # (tracker.dler.org and tracker2.dler.org) going down with the same fault is one problem, not a repeat
            mine = _nt_ip_keys(list(getattr(self, "ips", None) or []) + list((getattr(self, "recent_ips", None) or {}).keys()))
            # when it was first listed: for a tracker back after its own ban, its earlier listing (its sister's removal
            # from that first time mustn't count again now)
            listed = min([int(x) for x in (getattr(self, "added", None), (r or {}).get("added")) if x] or [0])
            prior += sum(_nt_removals(o) for h, o in REMOVED.items()
                         if h != host and mine & _nt_ip_keys(o.get("ips")) and not any(w in str(o.get("network") or "").lower() for w in _CDN_WORDS)
                         and (_nt_ban_end(h, o) <= listed
                              # banned for good, so its ban never runs out: it counts if that came before this name was listed
                              or (_nt_ban_end(h, o) == float("inf") and int(o.get("t") or 0) <= listed)))
            days = BAN_STEPS[min(prior, len(BAN_STEPS) - 1)]
            with _DENY_LOCK, open(_DENY_FILE, "a", encoding="utf-8") as fh:
                fh.write(f"{host}\n" if days is None else (f"{host} {int(time())}\n" if days == 30 else f"{host} {int(time())} {days}\n"))
        except OSError:
            logger.exception("failed to append denylist for %s", self.url)

    def update_ips(self) -> None:
        self.ips = []
        temp_ips: set[str] = set()
        try:
            for res in socket.getaddrinfo(self.host, None):
                temp_ips.add(str(res[4][0]))
        except OSError:
            pass
        if temp_ips:  # Order IPs per protocol, IPv6 first
            parsed_ips: list[IPv4Address | IPv6Address] = []
            for ip in temp_ips:
                parsed_ips.append(ip_address(ip))
            # is_global alone also accepts some reserved, multicast and site-local addresses.
            for ip in parsed_ips:
                if not scraper.ip_is_public(ip):
                    # cross-check: ask Cloudflare and Quad9 directly; delete only if neither gives a public address
                    pub = _nt_public_ips(self.host)
                    if pub is None or any(_nt_ip_public(x) for x in pub):
                        self.ips = None
                        raise _NtOurDNS(f"our resolver gave {ip}, not a public address, but public DNS gives {sorted(pub) if pub else 'no answer'}")
                    self.ips = None
                    self.to_be_deleted = True
                    _nt_removal_why(self.url, "its hostname no longer points to a public IP address", "dns")
                    raise RuntimeError(f"IP {ip} is not globally routable, removed")
            for ip in parsed_ips:
                if ip.version == 6:
                    self.ips.append(str(ip))
            for ip in parsed_ips:
                if ip.version == 4:
                    self.ips.append(str(ip))
        elif not self.ips:
            self.ips = None
            raise RuntimeError("Can't resolve IP")

    def refresh_recent_ips(self) -> None:
        now = int(time())
        if self.ips:
            for ip in self.ips:
                self.recent_ips[ip] = now
        self.recent_ips = {ip: ts for ip, ts in self.recent_ips.items() if now - ts <= IP_HISTORY_WINDOW}

    def update_ipapi_data(self) -> None:
        self.countries, self.networks, self.country_codes = [], [], []
        if self.ips:
            for ip in self.ips:
                ip_data = self.ip_api(ip).splitlines()
                if len(ip_data) == 3:
                    self.countries.append(ip_data[0])
                    self.country_codes.append(ip_data[1].lower())
                    self.networks.append(ip_data[2])

    # --- Adaptive (NTP-style) check interval, three tiers ----------------------------------
    #   healthy (no failure in the last 12 slots / 6 h): 30 -> 60 -> 90 -> 120 min, one step per success
    #   flaky   (up or down, but a failure in the last 6 h): every 15 min
    #   dead    (down, and no success in the last 6 h): every 30 min, no point hammering it
    # History is stored as wall-clock-aligned 30-minute slots. Two checks in the same slot
    # merge, and a failure anywhere in a slot makes the whole slot down. When a check lands
    # after a longer gap, the missing slots are filled with the previous state, or split
    # evenly between old and new state if it changed. The gap is capped so an outage of
    # this server itself can't hand out free uptime.
    SLOT = 1800
    ADAPT_MAX = 14400
    NORMAL_MAX = 3600
    PREMIUM_SCORE = 95  # displayed score 95 or above
    PREMIUM_CLEAN = 43200
    PREMIUM_LADDER = ((5400, 12), (7200, 24), (9000, 30), (10800, 36), (12600, 42), (14400, 48))  # (interval s, clean hours)

    def _emit_events(self) -> None:
        """Compare this tracker's state with last time and log any change to the event feed."""
        try:
            url, now = self.url, int(time())
            # the single status rule, with the feed's hysteresis (its previous state) and its storage form
            st, bad = feed_state(self, (LAST_STATE.get(url) or {}).get("st"))
            df = FAM_FAILS.get(url) or {}
            dead = [df["fam"]] if st != "down" and df.get("n", 0) >= PEER_FAIL_LIMIT and df.get("fam") else []
            prev = LAST_STATE.get(url)
            if self.to_be_deleted:
                why = _NT_DEL_REASON.pop(url, "no answer for 5+ days, or too unreliable: under 15% once dropouts are counted")
                _event(url, "removed", "removed from the list (" + why + ")")
                _removed_add(self, why, kind=_NT_DEL_KIND.pop(url, None))
                LAST_STATE.pop(url, None)
                _jsave(LAST_STATE, _LAST_STATE_FILE)
                return
            cur = {"st": st, "bad": bad, "dead": dead}
            if prev is None or prev.get("st") is None:  # no state yet (or a reinstated tracker's carried clock alone)
                if prev is None and now - int(self.added or 0) < 86400:
                    _event(url, "added", "added to the list")
                cur["since"] = now
            elif {k: prev.get(k) for k in ("st", "bad", "dead")} != cur:
                ago = _dur(prev.get("since") or now).replace("\u2007", "").strip()
                if st == "down" and prev["st"] != "down":
                    _nt_quiet(self) or _event(url, "down", f"went Down ({getattr(self, '_last_err', 'no answer')})")
                elif st != "down" and prev["st"] == "down":
                    _nt_quiet(self) or _event(url, "up", f"is back Up after {ago} down" + (f", but {_nt_bad_lbl(bad)}: {'; '.join(bad)}" if bad else (f", but {_NT_LBL[st]}: {_nt_why(st, self)}" if st in _NT_LBL else "")))
                elif st == "up_bad" and prev["st"] != "up_bad":
                    _event(url, "bad", "is " + _nt_bad_lbl(bad) + ": " + "; ".join(bad))
                elif st == "up_bad" and prev.get("bad") != bad:
                    _event(url, "bad", "is " + ("still Up/Bad, now" if _nt_bad_lbl(bad) == "Up/Bad" else "now Up/Broken") + ": " + "; ".join(bad))
                elif st == "up_good" and prev["st"] != "up_good":
                    _event(url, "good", "is Up/Good again")
                elif st in _NT_LBL and prev["st"] != st:
                    _event(url, "bad", f"is {_NT_LBL[st]}: {_nt_why(st, self)}")
                if st != "down" and prev["st"] != "down":
                    for f in set(dead) - set(prev.get("dead") or []):
                        _event(url, "family", f"IPv{f[-1]} address confirmed dead")
                    for f in set(prev.get("dead") or []) - set(dead):
                        _event(url, "family", f"IPv{f[-1]} address answering again")
                cur["since"] = now if prev["st"] != st else prev.get("since", now)
            else:
                cur["since"] = prev.get("since", now)
            cur.update(_bad_track(prev, st, now, bad))
            if prev != cur:
                LAST_STATE[url] = cur
                _jsave(LAST_STATE, _LAST_STATE_FILE)
        except Exception:
            logger.exception("event feed: failed for %s", self.url)

    def _offline_skip(self) -> None:
        """This monitor is offline: record nothing for the tracker and look again in ~5 minutes."""
        self.last_checked = int(time()) - int(self.interval or 900) + 300
        logger.info("%s check skipped: this monitor is offline", self.url)

    def _record(self, status: int) -> None:
        now = int(time())
        LAST_REC[self.url] = now  # the newest slot's time, for the daily summary
        # history can't be older than the tracker: trim legacy per-check entries beyond its age in slots
        cap = max(1, (now - int(self.added or 0)) // self.SLOT + 2) if self.added else None
        while cap and len(self.historic) > cap:
            self.historic.popleft()
        prev = int(getattr(self, "_prev_checked", 0) or 0)
        if not len(self.historic) or prev <= 0:
            self.historic.append(status)
            return
        gap = now // self.SLOT - prev // self.SLOT
        if gap <= 0:
            self.historic[-1] = min(self.historic[-1], status)
            return
        gap = min(gap, self.ADAPT_MAX // self.SLOT + 1)
        last = self.historic[-1]
        fill = gap - 1
        old = fill // 2 if status != last else fill
        for _ in range(old):
            self.historic.append(last)
        for _ in range(fill - old):
            self.historic.append(status)
        self.historic.append(status)

    def _next_interval(self) -> int:
        recent = list(self.historic)[-12:]
        if (self.status == 1 or _answers_elsewhere_now(self)) and _peer_unsettled(self.url):
            return 900  # its latest peer test disagrees with its status: look again soon (user's call, 2026-10-12)
        if self.status == 0:
            if 1 in recent:
                return 900  # just dropped / flapping: watch closely
            # dead ramp: 60 min, then +30 min per failed check, up to ADAPT_MAX
            return min(self.ADAPT_MAX, max(3600, (self.interval // 1800 + 1) * 1800))
        if 0 in recent:
            return 900
        if len(recent) < 3 or self.interval < 1800:
            return 1800
        # Premium ladder: score >= 95 and a clean record that grows with the interval (the longer
        # we look away, the longer the tracker must have been flawless). Everyone else tops out at NORMAL_MAX.
        step = (self.interval // 1800 + 1) * 1800
        if step <= self.NORMAL_MAX:
            return step
        if int(float(getattr(self, "_nt_base", self.uptime) or 0) + 0.5) < self.PREMIUM_SCORE:
            return self.NORMAL_MAX
        h = list(self.historic)
        clean = (len(h) - 1 - max(i for i, v in enumerate(h) if v == 0) if 0 in h else len(h)) * self.SLOT
        if self.last_downtime:
            clean = min(clean, int(time()) - int(self.last_downtime))
        best = self.NORMAL_MAX
        for iv, hrs in self.PREMIUM_LADDER:
            if iv <= step and clean >= hrs * 3600:
                best = iv
        return best

    def is_up(self) -> None:
        self.status = 1
        self.last_uptime = int(time())
        self._record(1)
        self.interval = self._next_interval()

    def is_down(self) -> None:
        self.status = 0
        self.last_downtime = int(time())
        partial = getattr(self, "_nt_partial", False)
        self._record(0.5 if partial else 0)
        if partial:  # no answer here, but our test clients in other countries got one: it works, it stays (user's call)
            ELSEWHERE[self.url] = self.last_downtime
            _jsave(ELSEWHERE, _ELSEWHERE_FILE)
        self._nt_partial = False
        self.interval = self._next_interval()

    @staticmethod
    def ip_api(ip: str) -> str:
        # The timeout matters: without one, an ip-api.com connection that was accepted but never answered blocked the
        # check loop for 11 days (2026-11-23 to 2026-12-04). A timeout is an OSError, so it ends as "Error".
        try:
            response = cast(HTTPResponse, request.urlopen("http://ip-api.com/line/" + ip + "?fields=country,countryCode,isp",
                                                          timeout=IP_API_TIMEOUT))
            tracker_info = response.read().decode("utf-8")
            sleep(1.35)  # Respect the queries per minute limit of IP-API
        except OSError:
            tracker_info = "Error"
        return tracker_info


def format_uptime_and_downtime_time(trackers_unprocessed: list[Tracker]) -> list[Tracker]:
    for tracker in trackers_unprocessed:
        if tracker.status == 1:
            tracker.peer_ok = PEER_OK.get(tracker.url)
            tracker.peer_fails = PEER_FAILS.get(tracker.url, 0)
            tracker.fake_n = FAKE_N.get(tracker.url)
            tracker.fake_fails = FAKE_FAILS.get(tracker.url, 0)
            tracker.deadfam = FAM_FAILS.get(tracker.url)
            tracker.fams = FAMS.get(tracker.url)
            tracker.inflated = INFLATED.get(tracker.url)
            tracker.stale = STALE.get(tracker.url)
            tracker.cid_ok = CID_OK.get(tracker.url)
            tracker.amp_ok = AMP_OK.get(tracker.url)
            tracker.status_epoch = tracker.last_downtime
            if not tracker.last_downtime:
                tracker.status_readable = "Up"
            else:
                tracker.status_readable = "Up " + _dur(tracker.last_downtime)
        elif tracker.status == 0:
            tracker.status_epoch = sys.maxsize
            tracker.down_why = DOWN_WHY.get(tracker.url)
            tracker.down_label = _nt_down_label(tracker.down_why)
            tracker.abroad = _answers_elsewhere_now(tracker)  # "Down from NZ": it answers our test clients abroad
            if not tracker.last_uptime:
                tracker.status_readable = "Down"
            else:
                tracker.status_readable = "Down " + _dur(tracker.last_uptime)

    _attach_extras(trackers_unprocessed)
    return trackers_unprocessed


def _dur(epoch):
    """Status duration as 'Dd HHh' (whole hours elapsed), e.g. '3d 04h'."""
    d = max(0, int(time()) - int(epoch))
    if d < 3600:
        return f"{d // 60:2d}m".replace(" ", "\u2007")  # under an hour: minutes
    h = f"{d % 86400 // 3600:2d}h".replace(" ", "\u2007")  # figure-space pad: digits line up
    return f"{d // 86400}d {h}" if d >= 86400 else h


# ---- every store of per-tracker records (keyed by the tracker's URL), declared in one place ----
# Making a store with _url_store() is what registers it: moving a tracker's records to a new URL, clearing its peer-test
# or protocol records, a restart, the tests and the admin tool all go by this one list (before, each kept a list of its
# own by hand, and a store missing from one was a bug that only showed after a restart or a reinstatement). A store is
# kept in its own data file (file), with the others in data/probe_state.json (probe: its key there), or in memory only.
# peer: cleared with the tracker's peer-test records (a reinstatement, a protocol change). protocol: cleared when a
# better protocol replaces it. tests/unit/test_stores.py fails on a module-level dict that's in neither list.
_STORES: dict = {}  # name -> {"file", "probe", "peer", "protocol", "check"}
_NOT_STORES = {  # module-level dicts that aren't per-tracker records, and why
    "BAD_TEXT": "constant", "FIX_DOWN": "constant", "_DOWN_WORDS": "constant", "_NT_ICON": "constant", "_NT_LBL": "constant",
    "REMOVED": "keyed by host, kept for good", "_DAILY_SAVE": "bookkeeping for daily.json's saves",
    "_NT_DEL_REASON": "a removal's reason, from the check that decides it to its event", "_NT_DEL_KIND": "the same, which rule",
}


def _url_store(name, file=None, probe=None, peer=False, protocol=False, check=None):
    """Register a store and give its starting contents: its file's, else empty (a probe store is filled by
    _probe_load). check(d): the file's contents are usable (else it's set aside and the store starts empty)."""
    _STORES[name] = {"file": file, "probe": probe, "peer": peer, "protocol": protocol, "check": check}
    return _store_load(name)


def _store_load(name):
    """A store's contents as its file holds them (a restart reads them this way)."""
    from newtrackon import store
    s = _STORES[name]
    if not s["file"]:
        return {}
    d = store.load(s["file"], kind=dict)
    if d and s["check"] and not s["check"](d):
        store.set_aside(s["file"], "isn't laid out as %s expects" % name)
        return {}
    return d


# Peer-test results by URL, kept in memory (the web page builds Tracker objects from the DB, which has no column for this).
PEER_OK: dict = _url_store("PEER_OK", probe="peer_ok", peer=True)


import json as _json, os as _os
PEER_FAIL_LIMIT = 3      # this many failed peer tests (or fake-peer results) in the last PEER_WINDOW ...
PEER_FAIL_CAP = 50.0     # ... caps the score here (1 star, red, out of every score-based API list)


class _Count:
    """A read-only {url: n} whose numbers are counted from the histories when asked: never stored apart from them, so
    they can't disagree with them."""

    def __init__(self, count):
        self._count = count

    def get(self, url, default=0):
        return self._count(url) or default

    def __getitem__(self, url):
        return self._count(url)

    def __contains__(self, url):
        return bool(self._count(url))


# peer_fails.json and fake_fails.json held these counts until 2026-10-13. They're still written, so an image from before
# then reads the right counts after a rollback; nothing reads them now.
_PEER_FAILS_FILE = "data/peer_fails.json"
_PEER_FAILS_SAVED: dict = _url_store("_PEER_FAILS_SAVED", _PEER_FAILS_FILE, peer=True)


# Fake-peer / inflated-count checks (random-hash authenticity tests).
FAKE_N: dict = _url_store("FAKE_N", probe="fake_n", peer=True)  # url -> fake peers seen at latest test
INFLATED: dict = _url_store("INFLATED", probe="inflated", peer=True)  # url -> (seeders, leechers) reported when the truth is 1/1
_FAKE_FAILS_FILE = "data/fake_fails.json"
_FAKE_FAILS_SAVED: dict = _url_store("_FAKE_FAILS_SAVED", _FAKE_FAILS_FILE, peer=True)  # for a rollback only


# Fake peers: judged over the last PEER_WINDOW probe results like the peer test, not a streak, so returning
# fake peers every other check can't dodge it. FAKE_FAILS[url] = fakes in that window.
_FAKE_HIST_FILE = "data/fake_hist.json"
FAKE_HIST: dict = _url_store("FAKE_HIST", _FAKE_HIST_FILE, peer=True)
FAKE_FAILS = _Count(lambda url: (FAKE_HIST.get(url) or []).count(1))


def _fake_hist_add(url, fake):
    h = ((FAKE_HIST.get(url) or []) + [1 if fake else 0])[-PEER_WINDOW:]
    FAKE_HIST[url] = h
    _jsave(FAKE_HIST, _FAKE_HIST_FILE)
    _ctr_set(_FAKE_FAILS_SAVED, _FAKE_FAILS_FILE, url, h.count(1))


def _ctr_set(d, path, url, n):
    if d.get(url, 0) == n:
        return
    if n:
        d[url] = n
    else:
        d.pop(url, None)
    _jsave(d, path)


# Informational tracker-hygiene checks (no score effect).
STALE: dict = _url_store("STALE", probe="stale", peer=True)  # url -> True if it keeps handing out a peer after 'stopped'
CID_OK: dict = _url_store("CID_OK", probe="cid_ok", protocol=True)  # url -> True if it rejects a made-up UDP connection ID, False if it accepts one
CID_T: dict = _url_store("CID_T", probe="cid_t", protocol=True)  # url -> when that was last tested
CID_EVERY = 86400  # once a day: the made-up ID is the one request no real client sends
# HTTP(S): does it accept an info hash holding byte 0x26 ('&')? Some decode the query before splitting it on '&' and
# refuse such hashes: about 1 in 13 real torrents can't use them. Not a status or score matter (it works for the
# rest), but it keeps the tracker out of the clean lists (/api/clean, good=true): user's call 2026-10-14.
AMP_OK: dict = _url_store("AMP_OK", probe="amp_ok", protocol=True)  # url -> True if accepted, False if refused
AMP_T: dict = _url_store("AMP_T", probe="amp_t", protocol=True)  # url -> when that was last tested
# url -> [latency, interval] points taken off at its last score: the page explains the score with these, not with
# the latency now (measured every 2 h, so it moves between checks)
SCORE_PEN: dict = _url_store("SCORE_PEN", probe="score_pen")
# url -> the quality-test cap (50 or 0) its last score was held to, absent if none: the page shows the figure. Its own
# store, not a third item in SCORE_PEN, so an older image after a rollback still reads SCORE_PEN's pairs
SCORE_CAP: dict = _url_store("SCORE_CAP", probe="score_cap")
AMP_EVERY = 86400  # once a day per tracker, like the connection-ID test


# Persist latest probe results so restarts don't blank the status marks.
_PROBE_FILE = "data/probe_state.json"


def _probe_save():
    g = globals()
    _jsave({s["probe"]: g[n] for n, s in _STORES.items() if s["probe"]}, _PROBE_FILE)


def _probe_load():
    """Fill the probe stores from data/probe_state.json (at start, and a simulated restart)."""
    g = globals()
    try:
        st = __import__("newtrackon.store", fromlist=["load"]).load(_PROBE_FILE, kind=dict)
        for n, s in _STORES.items():
            if s["probe"]:
                v = st.get(s["probe"], {})
                g[n].update({k: (tuple(x) if x else x) for k, x in v.items()} if n == "INFLATED" else v)
    except Exception:
        logger.exception("could not read %s", _PROBE_FILE)


_probe_load()


# Dual-stack test. FAMS: {url: {"v4": bool, "v6": bool}}; FAM_FAILS: {url: {"n": consecutive fails, "fam": "v4"|"v6"}}
_FAM_FAILS_FILE = "data/fam_fails.json"
_FAMS_FILE = "data/fams.json"


def _jload(path):
    from newtrackon import store
    return store.load(path)


def _jsave(d, path):
    from newtrackon import store
    store.save(d, path)


FAM_FAILS: dict = _url_store("FAM_FAILS", _FAM_FAILS_FILE, protocol=True)
FAMS: dict = _url_store("FAMS", _FAMS_FILE, protocol=True)
_DOWN_WHY_FILE = "data/down_why.json"
DOWN_WHY: dict = _url_store("DOWN_WHY", _DOWN_WHY_FILE, protocol=True)


def _nt_down_label(raw):
    """Short label for a recorded failure cause. None if unrecognised (the page then shows plain Down)."""
    r = str(raw or "").lower()
    if not r:
        return None
    if "tracker error message" in r or "error while announcing" in r or "error while trying to get a connection response" in r:
        return "Rejected"  # the tracker answered with its own error message (first: the message may mention timeouts etc.)
    if "try again" in r or "name or service" in r or "resolve" in r or "nodename" in r or "getaddrinfo" in r or "no address" in r:
        return "DNS"
    if "timeout" in r or "timed out" in r:
        return "Timeout"
    # "no route to host": what a firewall's REJECT rule (icmp-host-prohibited) looks like from here
    if "refused" in r or "connection failed" in r or "unreachable" in r or "reset" in r or "no route" in r:
        return "Refused"
    if "ssl" in r or "tls" in r or "certificate" in r:
        return "TLS"
    if "http" in r and __import__("re").search(r"\b[45]\d\d\b", r):
        return "HTTP error"
    return None


# Sections of /fix, by problem. One rule for the table, the tracker page and the Telegram messages.
FIX_DOWN = {"DNS": "down-dns", "Timeout": "down-timeout", "Refused": "down-refused", "TLS": "down-tls", "HTTP error": "down-http",
            "Rejected": "down-rejected"}
_FORCE_FILE = "data/force_check.json"
# URLs a visitor asked to check again now (rate-limited in ntextra); the check loop takes them next. Saved, so a restart
# (a deploy) doesn't lose them.
FORCE_CHECK: set = set(_jload(_FORCE_FILE) or [])


def force_check_add(url):
    FORCE_CHECK.add(url)
    _jsave(sorted(FORCE_CHECK), _FORCE_FILE)


def force_check_taken(urls):
    FORCE_CHECK.difference_update(urls)
    _jsave(sorted(FORCE_CHECK), _FORCE_FILE)


def _nt_fix_for_event(ev):
    """The /fix section for a feed event, or None if it isn't a problem."""
    kind, text = ev.get("type"), str(ev.get("text") or "")
    low = text.lower()
    if kind == "down":
        return FIX_DOWN.get(_nt_down_label(text), "down")
    if kind == "family":
        return "dead-address" if "dead" in low else None
    if kind == "up" and "but" not in low:
        return None
    if kind == "removed":
        return "removed"
    if kind not in ("bad", "up"):
        return None
    if "fake peers" in low:
        return "fake-peers"
    if "separate servers" in low:
        return "split-swarm"
    if ("no peers" in low or "side doesn't share peers" in low) and NAT_SEEN.get(ev.get("url")):
        return "hidden-address"  # it hands out an address nobody can reach: that's the fault to fix
    if "no peers" in low:
        return "no-peers"
    if "address is dead" in low or "side doesn't share peers" in low:
        return "dead-address"
    if "up/slow" in low:
        return "slow"
    if "up/unreliable" in low or "up/junk" in low:
        return "unreliable"
    return None


def _nt_down_why_set(url, raw):
    try:
        DOWN_WHY[url] = str(raw)[:200]
        _jsave(DOWN_WHY, _DOWN_WHY_FILE)
    except Exception:
        pass




FAM_RECOVER = 2  # good checks in a row before a confirmed-dead address counts as answering again (3 failures confirm it)
FAM_HIST_N = 20  # per-family answers kept for the tracker page ("IPv6 answered 2 of the last 20 checks")
_FAM_HIST_FILE = "data/fam_hist.json"
FAM_HIST: dict = _url_store("FAM_HIST", _FAM_HIST_FILE, protocol=True)  # url -> {"v4": [1, 0, ...], "v6": [...]}, oldest first


def _fam_set(url, fam, res=None):
    if res is not None and FAMS.get(url) != res:
        if res:
            FAMS[url] = res
        else:
            FAMS.pop(url, None)
        _jsave(FAMS, _FAMS_FILE)
    if res:
        h = FAM_HIST.setdefault(url, {})
        for k, v in res.items():
            h[k] = (h.get(k, []) + [1 if v else 0])[-FAM_HIST_N:]
        _jsave(FAM_HIST, _FAM_HIST_FILE)
    cur = FAM_FAILS.get(url)
    if fam:
        new = {"n": (cur or {}).get("n", 0) + 1 if (cur or {}).get("fam") == fam else 1, "fam": fam}
    elif cur and cur.get("n", 0) >= PEER_FAIL_LIMIT:
        # confirmed dead: one lucky answer doesn't bring it back, FAM_RECOVER good checks in a row do
        ok = cur.get("ok", 0) + 1
        new = None if ok >= FAM_RECOVER else dict(cur, ok=ok)
    else:
        new = None
    if new != cur:
        if new:
            FAM_FAILS[url] = new
        else:
            FAM_FAILS.pop(url, None)
        _jsave(FAM_FAILS, _FAM_FAILS_FILE)


# Peer test: judge the last PEER_WINDOW conclusive results (n/a ignored), not just a streak.
PEER_WINDOW = 6
_PEER_HIST_FILE = "data/peer_hist.json"
PEER_HIST: dict = _url_store("PEER_HIST", _PEER_HIST_FILE, peer=True)


# Peer results are also kept per family ("v4"/"v6"), since a tracker can share peers on one and not the other. (Files
# from before 2026-10-06 also have a "?" list, from before families were told apart: it's ignored.)
_PEER_HIST_FAM_FILE = "data/peer_hist_fam.json"
PEER_HIST_FAM: dict = _url_store("PEER_HIST_FAM", _PEER_HIST_FAM_FILE, peer=True)  # url -> {"v4": [1, 0, ...], "v6": [...]}, oldest first


def _peer_fams(url):
    """The per-family histories that count. A family counts once it has PEER_WINDOW // 2 results (one result is no
    evidence); until one does, whatever results there are."""
    h = {k: v for k, v in (PEER_HIST_FAM.get(url) or {}).items() if k in ("v4", "v6")}
    return {k: v for k, v in h.items() if len(v) >= PEER_WINDOW // 2} or {k: v for k, v in h.items() if v}


def _peer_fam_bad(url):
    """'v4'/'v6' if that family fails the peer test (3+ of its last 6) while another family passes: partly broken.
    Not for a split swarm: there which family fails is down to which server each client lands on."""
    if _split(url):
        return None
    fams = _peer_fams(url)
    bad = [k for k, v in fams.items() if v.count(0) >= PEER_FAIL_LIMIT]
    good = [k for k, v in fams.items() if v.count(0) < PEER_FAIL_LIMIT and len(v) >= PEER_WINDOW // 2]
    return bad[0] if bad and good else None


_SPLIT_FILE = "data/split_hist.json"
SPLIT_HIST: dict = _url_store("SPLIT_HIST", _SPLIT_FILE, peer=True)  # url -> last PEER_WINDOW peer tests: 1 = B was handed back only itself, without A
SPLIT_MIN = 2  # that many of the last PEER_WINDOW tests, while some tests pass: separate servers not sharing swarms
SPLIT_MIN_RATE = 1 / 3  # and at least this share of its peer tests pass, or clients rarely meet: that's no peers (Up/Bad)


def _split_add(url, flag):
    h = (SPLIT_HIST.get(url, []) + [1 if flag else 0])[-PEER_WINDOW:]
    if any(h) or url in SPLIT_HIST:
        SPLIT_HIST[url] = h
        _jsave(SPLIT_HIST, _SPLIT_FILE)


def _split_info(url):
    """{'split', 'of', 'passed', 'tests'} when the tracker splits its swarms across separate servers: in SPLIT_MIN+ of its
    last peer tests client B got only itself back (the server it reached had never seen A), while other tests passed."""
    h = SPLIT_HIST.get(url) or []
    if h.count(1) < SPLIT_MIN:
        return None
    fams = {k: v for k, v in (PEER_HIST_FAM.get(url) or {}).items() if k in ("v4", "v6")} or _peer_fams(url)
    passed, tests = sum(v.count(1) for v in fams.values()), sum(len(v) for v in fams.values())
    if not passed:
        return None  # never shares anything: that's no peers, not a split
    return {"split": h.count(1), "of": len(h), "passed": passed, "tests": tests}


def _split(url):
    """A split swarm that still works for a fair share of clients (SPLIT_MIN_RATE of the tests pass, corpscorp: about half):
    Up/Broken, never Up/Bad, and no IP family is blamed. Splits where clients rarely meet (tracker.dler.org: 1 in 10)
    are no peers: Up/Bad, with the split explained on its page."""
    i = _split_info(url)
    return i if i and i["passed"] >= SPLIT_MIN_RATE * i["tests"] else None


# Delayed peer test (watch-only for now: shown on the tracker page and in the API, no effect on the status). Once a
# day per tracker and family, on a family that passes the instant test: client A announces, and minutes later client
# B must still be handed it. A tracker that forgets peers in seconds passes the instant test but is useless to real
# clients. The wait is capped at 80% of the tracker's own announce interval, so a tracker isn't faulted for dropping
# peers that should have re-announced by then.
DELAYED_EVERY = 20 * 3600
DELAYED_RANGE = (300, 900)
DELAYED_AFFECTS_STATUS = False
_DELAYED_FILE = "data/delayed_hist.json"
DELAYED_HIST: dict = _url_store("DELAYED_HIST", _DELAYED_FILE, peer=True)  # url -> {fam: {"r": [1, 0, ...], "t": last start, "last": {...}}}
DELAYED_PENDING: list = []  # [due time, state from scraper.delayed_start, start time]: in memory (a restart drops them)


def _delayed_wait(url):
    import random as _r
    wait = _r.uniform(*DELAYED_RANGE)
    iv = ANN_IV.get(url)
    if isinstance(iv, int) and iv > 0:
        wait = max(60.0, min(wait, 0.8 * iv))
    return wait


def _delayed_maybe_start(url, fam):
    """Start a delayed peer test on this family if it hasn't had one for DELAYED_EVERY. True if one was started."""
    e = (DELAYED_HIST.get(url) or {}).get(fam) or {}
    if fam not in ("v4", "v6") or time() - e.get("t", 0) < DELAYED_EVERY or any(p[1]["url"] == url for p in DELAYED_PENDING):
        return False
    wait = _delayed_wait(url)
    st = scraper.delayed_start(url, fam)
    DELAYED_HIST.setdefault(url, {}).setdefault(fam, {})["t"] = int(time())  # also when A couldn't announce: try tomorrow
    _jsave(DELAYED_HIST, _DELAYED_FILE)
    if st:
        DELAYED_PENDING.append([time() + wait, st, time()])
        logger.info("%s delayed peer test on %s started: B asks in %d min", url, fam, round(wait / 60))
    return bool(st)


def delayed_due(now=None):
    """From the check loop: finish the delayed peer tests that are due."""
    now = now or time()
    for item in [p for p in DELAYED_PENDING if p[0] <= now]:
        DELAYED_PENDING.remove(item)
        url, fam = item[1]["url"], item[1]["fam"]
        try:
            ok, extra = scraper.delayed_finish(item[1])
        except Exception:
            logger.exception("delayed peer test failed for %s", url)
            continue
        after = int(time() - item[2])
        if ok is None:
            logger.info("%s delayed peer test on %s: no verdict (no VPN exit answered)", url, fam)
            continue
        e = DELAYED_HIST.setdefault(url, {}).setdefault(fam, {})
        e["r"] = (e.get("r", []) + [1 if ok else 0])[-PEER_WINDOW:]
        e["last"] = {"ok": bool(ok), "after_s": after, "t": int(time()), "seen": extra.get("seen")}
        _jsave(DELAYED_HIST, _DELAYED_FILE)
        logger.info("%s delayed peer test on %s after %d min: %s", url, fam, round(after / 60), "PASS" if ok else "FAIL")


_PEER_SEEN_FILE = "data/peer_seen.json"
PEER_SEEN: dict = _url_store("PEER_SEEN", _PEER_SEEN_FILE, peer=True)  # url -> {"v4"/"v6": what client B was handed in the last peer test, + "ok", "t"}


def _peer_seen_set(url, fam, seen, ok):
    if fam not in ("v4", "v6") or not seen:
        return
    PEER_SEEN.setdefault(url, {})[fam] = {**seen, "ok": bool(ok), "t": int(time())}
    _jsave(PEER_SEEN, _PEER_SEEN_FILE)


_NAT_FILE = "data/nat_seen.json"
NAT_SEEN: dict = _url_store("NAT_SEEN", _NAT_FILE, peer=True)  # url -> {"v4"/"v6": {"ip": private address it handed out, "t"}}: hides clients' addresses


def _nat_seen_set(url, fam, ip):
    """Note (or clear) that this family's peer test got client A back with a private address instead of its real one."""
    if fam not in ("v4", "v6"):
        return
    cur = (NAT_SEEN.get(url) or {}).get(fam)
    if ip:
        if not cur or cur.get("ip") != ip:
            NAT_SEEN.setdefault(url, {})[fam] = {"ip": ip, "t": int(time())}
            _jsave(NAT_SEEN, _NAT_FILE)
    elif cur:
        NAT_SEEN[url].pop(fam, None)
        if not NAT_SEEN[url]:
            NAT_SEEN.pop(url)
        _jsave(NAT_SEEN, _NAT_FILE)


def _addr_cause(ip):
    """What the address client A came back as says about the tracker's setup: (what it is, the cause as a sentence).
    127.0.0.1 is a proxy on its own machine, 0.0.0.0 or 255.255.255.255 a placeholder from the tracker program itself,
    172.16/12 almost always Docker, other private ranges NAT or a LAN, and someone else's public address a proxy or CDN."""
    import ipaddress
    try:
        a = ipaddress.ip_address(str(ip).split("%")[0].strip("[]"))
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
    except ValueError:
        a = None
    if a is not None and a.is_loopback:
        return ("a loopback address", "Something on the tracker's own machine, such as a reverse proxy, a port forward or a "
                "tunnel, passes every connection on to it without the client's real address")
    if a is not None and (a.is_unspecified or a.is_multicast or a.is_reserved):  # 0.0.0.0, ::, 255.255.255.255, 240/4
        return ("an invalid address", "The tracker doesn't keep clients' real addresses and hands out a placeholder instead: "
                "a bug or a setting in the tracker program, often when it can't handle IPv6 clients")
    if a is not None and a.version == 4 and a in ipaddress.ip_network("172.16.0.0/12"):
        return ("a private address", "That almost always means Docker: traffic reaches the tracker through Docker's port "
                "proxy, which replaces each client's address with the container's gateway")
    if a is not None and a.is_global:
        return ("a proxy or CDN's address", "A proxy or CDN in front of it, such as Cloudflare, hides clients' addresses, "
                "and the tracker doesn't read the real one from the header the proxy passes on")
    return ("a private address", "Something in front of it, such as NAT, a load balancer or a proxy, replaces each client's "
            "address with its own")


def _seen_sentence(s):
    """What client B was handed in a peer test (a PEER_SEEN entry), in plain words (no full stop at the end)."""
    if s.get("swarm_empty"):
        return ("it ignores our second test client's network, and a second client from this server got nothing back, with "
                "nobody counted: it isn't tracking the torrent at all")
    counts = ""
    if s.get("seeds") is not None or s.get("leech") is not None:
        counts = " (it reported %s seeder%s, %s leecher%s)" % (s.get("seeds", 0) or 0, "" if (s.get("seeds") or 0) == 1 else "s",
                                                               s.get("leech", 0) or 0, "" if (s.get("leech") or 0) == 1 else "s")
    cause = None
    if s.get("a") == "ok":
        out = "our second test client was handed our first one, with its real address: clients find each other"
    elif s.get("a") in ("private", "other") and s.get("a_ip"):
        what, cause = _addr_cause(s["a_ip"])
        out = "our second test client was handed our first one as %s, %s nobody can connect to" % (s["a_ip"], what)
    elif s.get("self"):
        out = ("our second test client was handed back only itself: the server it reached had never seen our first client"
               + counts)
    elif (s.get("seeds") or 0) >= 1:
        out = "our second test client was handed no peers at all" + counts + ", so it counted our first client but didn't hand it out"
    else:
        out = "our second test client was handed no peers at all" + counts
    if s.get("foreign"):
        out += ", plus %d peer%s that can't exist (fake)" % (s["foreign"], "" if s["foreign"] == 1 else "s")
    return out + (". " + cause if cause else "")


def _peer_evidence(url, before=None):
    """[(family, what client B was handed)] for each family whose last peer test failed, from PEER_SEEN (or, without it,
    an unusable address in NAT_SEEN). With `before` (a removal time), evidence from later checks is left out."""
    out, seen = [], PEER_SEEN.get(url) or {}
    for fam in ("v4", "v6"):
        s = seen.get(fam)
        if isinstance(s, dict) and (before is None or int(s.get("t") or 0) <= before):
            if not s.get("ok"):
                out.append((fam, s))
            continue
        n = (NAT_SEEN.get(url) or {}).get(fam)
        if isinstance(n, dict) and n.get("ip") and (before is None or int(n.get("t") or 0) <= before):
            out.append((fam, {"a": "private", "a_ip": n["ip"]}))
    return out


def _peer_cause(url, before=None):
    """A few words for why its peer test fails, for the removal reason: what client B was handed. None without evidence."""
    ev = _peer_evidence(url, before)
    for fam, s in ev:
        if s.get("a") in ("private", "other") and s.get("a_ip"):
            return "over IPv%s it gave out every client's address as %s" % (fam[-1], s["a_ip"])
    if any(s.get("swarm_empty") for _, s in ev):
        return "it wasn't tracking the torrents announced to it (it counted nobody)"
    if ev and ((SPLIT_HIST.get(url) or []).count(1) >= SPLIT_MIN or any(s.get("self") for _, s in ev)):
        return "its servers don't share swarms, so clients rarely met"
    if any((s.get("seeds") or 0) >= 1 for _, s in ev):
        return "it counted our test client but never handed it to a second one"
    if ev:
        return "a second client was never told about the first"
    return None


def _peer_fix(url, before=None, fake=False):
    """The /fix section for a peer-test failure, from the evidence."""
    ev = _peer_evidence(url, before)
    if any(s.get("a") in ("private", "other") and s.get("a_ip") for _, s in ev):
        return "hidden-address"
    if fake:
        return "fake-peers"
    if ev and ((SPLIT_HIST.get(url) or []).count(1) >= SPLIT_MIN or any(s.get("self") for _, s in ev)):
        return "split-swarm"
    return "no-peers"


_DOWN_WORDS = {"DNS": "its name didn't resolve", "Timeout": "timed out", "Refused": "connection refused",
               "TLS": "TLS or certificate error", "HTTP error": "HTTP error", "Rejected": "it rejected our requests"}


def _hist_up(hist):
    """(share of checks it answered, times it dropped out) from a removal record's 'hist' string ('1', 'h', '0' per slot)."""
    if not hist:
        return None
    up = sum(1 for c in hist if c != "0")
    drops = sum(1 for a, b in zip(hist, hist[1:]) if a != "0" and b == "0")
    return round(100 * up / len(hist)), drops


def _removal_detail(rec, before=None):
    """What the checks saw, in plain sentences, and the /fix section, for a removed tracker's page: (sentences, anchor).
    Built from the stores when it's removed and kept in its record. For records from before that, `before` (the removal
    time) keeps out anything a later check saw. Nothing is guessed: no evidence, no sentence."""
    url, low = rec.get("url") or "", str(rec.get("reason") or "").lower()
    out, fix = [], None
    upbad = "(up/bad)" in low
    useless = low.startswith("not working")
    # records from before 2026-10-12 didn't say which of the two it was ("down, or answering without handing out peers"):
    # a failed peer test is shown only if one was recorded
    peers = upbad or (useless and "without usable peers" in low) or (useless and "or answering without" in low and _peer_evidence(url, before))
    if "no conclusive peer test" in low:  # its failures were the 7-day rule's, not failed tests: say what it was
        out.append("No conclusive peer test for 7 days or more: our second test client was never told anything about the first "
                   "(only the first one ever got an answer), so it couldn't show that it shares peers. From then on each "
                   "check counted as a failed test.")
        return out, "no-peers"
    if peers:
        fake = "fake peers" in low
        for fam, s in _peer_evidence(url, before):
            out.append("Last IPv%s peer test: %s." % (fam[-1], _seen_sentence(s)))
        fams = {k: v for k, v in (PEER_HIST_FAM.get(url) or {}).items() if k in ("v4", "v6") and v} or _peer_fams(url)
        if _peer_evidence(url, before) or before is None:
            for k, v in sorted(fams.items()):
                out.append("Passed %d of its last %d IPv%s peer tests." % (v.count(1), len(v), k[-1]))
            if fake and FAKE_HIST.get(url):
                h = FAKE_HIST[url]
                out.append("Returned peers that can't exist, for a random torrent only this site knows, in %d of its last %d checks."
                           % (h.count(1), len(h)))
        fix = _peer_fix(url, before, fake)
    if useless or low.startswith("no answer") or low.startswith("too unreliable"):
        why = DOWN_WHY.get(url)
        if why and (low.startswith("no answer") or "no answer in" in low or "down now" in low or (useless and not peers)):
            out.append("Last error: %s" % why)
            fix = fix or FIX_DOWN.get(_nt_down_label(why), "down")
        elif low.startswith("no answer"):
            fix = fix or "down"
        if rec.get("last_up"):
            out.append("Last successful check: %s." % __import__("datetime").datetime.fromtimestamp(
                int(rec["last_up"]), __import__("datetime").timezone.utc).strftime("%-d %b %Y %H:%M UTC"))
        hu = _hist_up(rec.get("hist"))
        if hu:
            out.append("Over its last %g days listed it answered in %d%% of checks and dropped out %d time%s."
                       % (round(len(rec["hist"]) / 48, 1), hu[0], hu[1], "" if hu[1] == 1 else "s"))
        if low.startswith("too unreliable"):
            fix = "unreliable"
    if low.startswith("up/junk or up/broken"):  # since 2026-10-12: says what it was at the end
        fix = ("split-swarm" if "share swarms" in low else "unreliable" if "score is under 50" in low
               else "hidden-address" if "side doesn't share peers" in low and _peer_evidence(url, before) and
               any(x.get("a") in ("private", "other") for _, x in _peer_evidence(url, before)) else "dead-address")
    elif low.startswith("its ipv"):
        fix = "dead-address"
    elif "up/junk" in low:
        fix = "unreliable"
    if "whitelist" in low or "passkey" in low:
        w = WARNINGS.get(url) or {}
        if w.get("msg") and (before is None or int(w.get("t") or 0) <= before):
            out.append("Its own reply said: \u201c%s\u201d." % w["msg"])
        out.append("A public list can only use trackers that accept any torrent, so that's a choice, not a fault.")
    if "hostname" in low:
        fix = "down-dns"
    return out, fix


def _peer_fails(url):
    """Failed peer tests in the last PEER_WINDOW, on the family that does best ("hands out no peers" needs every family
    to fail; one failing family is _peer_fam_bad). 0 for a split swarm: it still works for clients on the same server."""
    if _split(url):
        return 0
    fams = _peer_fams(url)
    return min(v.count(0) for v in fams.values()) if fams else (PEER_HIST.get(url) or []).count(0)


PEER_FAILS = _Count(_peer_fails)


def _peer_hist_add(url, ok, fam=None):
    hf = PEER_HIST_FAM.setdefault(url, {})
    h = ((PEER_HIST.get(url) or []) + [1 if ok else 0])[-PEER_WINDOW:]
    PEER_HIST[url] = h
    # fam "*": a result for the tracker as a whole (7 days inconclusive), counted on every family that counts, or on every
    # family it publishes if none has results yet. (Filed under the old "?" alone, a dual-stack tracker whose test was
    # never conclusive was never judged on it: the removal rules wait for evidence on each family.)
    keys = [fam] if fam in ("v4", "v6") else (list(_peer_fams(url)) or [k for k in ("v4", "v6") if k in (FAMS.get(url) or {})] or ["v4"])
    for key in keys:
        hf[key] = (hf.get(key, []) + [1 if ok else 0])[-PEER_WINDOW:]
    _jsave(PEER_HIST, _PEER_HIST_FILE)
    _jsave(PEER_HIST_FAM, _PEER_HIST_FAM_FILE)
    _ctr_set(_PEER_FAILS_SAVED, _PEER_FAILS_FILE, url, _peer_fails(url))


# A peer test that's never conclusive (only our first test client is ever answered) would freeze its last 6 results
# for good. After PEER_NA_DAYS with no conclusive result, while the test works for other trackers, each check counts
# as a failure: it can't show that it shares peers.
PEER_NA_DAYS = 7
_PEER_LAST_FILE = "data/peer_last.json"
PEER_LAST: dict = _url_store("PEER_LAST", _PEER_LAST_FILE, peer=True)  # url -> last conclusive peer test (or when we started waiting for one)
_PEER_ANY = [0.0]  # last conclusive peer test for any tracker: the test itself works


def _peer_unsettled(url):
    """Its latest peer test disagrees with its last 6: failing (or fake peers) while it isn't Up/Bad for it yet, or passing
    while it still is. Checked again in 15 minutes then, so Up/Bad shows within the hour instead of after up to 3 long check
    intervals, and so does a fix. Not for separate servers that don't share swarms: those pass and fail by turns."""
    if _split(url):
        return False
    ok, bad = PEER_OK.get(url), PEER_FAILS.get(url, 0) >= PEER_FAIL_LIMIT
    fake, fake_bad = bool(FAKE_N.get(url)), FAKE_FAILS.get(url, 0) >= PEER_FAIL_LIMIT
    return (ok is False and not bad) or (ok is True and bad) or fake != fake_bad


def _peer_na_failing(url, now=None):
    """No conclusive peer test for PEER_NA_DAYS while the test works for others: each check counts as a failure (below)."""
    now = now or time()
    return url in PEER_LAST and now - PEER_LAST[url] >= PEER_NA_DAYS * 86400 and now - _PEER_ANY[0] < 3600


def _peer_conclusive(url, ok, now=None):
    now = now or time()
    if ok is not None:
        if ok != "exit_blocked":  # only a real verdict shows the test itself works
            _PEER_ANY[0] = now
        if now - PEER_LAST.get(url, 0) < 3600:
            return  # saved at most hourly
        PEER_LAST[url] = int(now)
    elif url not in PEER_LAST:
        PEER_LAST[url] = int(now)  # start waiting from now
    elif _peer_na_failing(url, now):
        logger.info("%s peer test inconclusive for %d+ days: counted as a failure", url, PEER_NA_DAYS)
        _peer_hist_add(url, False, "*")
        return
    else:
        return
    _jsave(PEER_LAST, _PEER_LAST_FILE)


_ONLINE = [0.0, True]
_FAILSTREAK = [0]  # consecutive failed checks across all trackers (reset by any success)


def _monitor_online() -> bool:
    """Is this monitor itself online (network AND DNS)? Asked only when a tracker check fails.
    'online' is cached 5 min, 'offline' 60 s; 2+ failures in a row with no success between bypass the cache,
    so an outage is spotted within one failed check."""
    import socket as _s
    now = time()
    _FAILSTREAK[0] += 1
    age = now - _ONLINE[0]
    if (_ONLINE[1] and age < 300 and _FAILSTREAK[0] < 2) or (not _ONLINE[1] and age < 60):
        return _ONLINE[1]
    ok = False
    for host in ("1.1.1.1", "8.8.8.8", "9.9.9.9", "2606:4700:4700::1111", "2001:4860:4860::8888"):
        try:
            with _s.create_connection((host, 443), timeout=3):
                ok = True
                break
        except OSError:
            continue
    if ok:  # network works; also require working DNS, or every tracker lookup fails and gets blamed on the trackers
        ok = False
        for name in ("one.one.one.one", "dns.google", "quad9.net"):
            try:
                _s.getaddrinfo(name, 443)
                ok = True
                break
            except OSError:
                continue
    _ONLINE[0], _ONLINE[1] = now, ok
    if ok:
        _FAILSTREAK[0] = 0  # confirmed online: these failures are the trackers' own
    else:
        logger.warning("monitor has no internet or DNS: tracker failures are not being recorded")
    return ok


# ---- extras: tracker's own announce interval, latency by region, stats, same-operator groups ----
_ANN_IV_FILE = "data/ann_iv.json"
_REGION_FILE = "data/region_lat.json"
ANN_IV: dict = _url_store("ANN_IV", _ANN_IV_FILE, protocol=True)
REGION_LAT: dict = _url_store("REGION_LAT", _REGION_FILE)


_WARN_FILE = "data/warnings.json"
WARNINGS: dict = _url_store("WARNINGS", _WARN_FILE, protocol=True)  # url -> {"msg", "t"}: the 'warning message' in its last successful reply


def _warn_set(url, msg):
    """Keep the tracker's own warning (e.g. 'Require passkey'), or clear it once a reply has none. Saved only on change."""
    msg = str(msg).strip()[:200] if msg else ""
    cur = (WARNINGS.get(url) or {}).get("msg", "")
    if msg == cur:
        return
    if msg:
        WARNINGS[url] = {"msg": msg, "t": int(time())}
    else:
        WARNINGS.pop(url, None)
    _jsave(WARNINGS, _WARN_FILE)


# The HTTP(S) peer test was reviewed on 2026-10-05 (10 of 27 HTTP trackers failed it vs 3 of 49 UDP): reproduced by hand,
# every failing one was genuinely broken (records nobody, fixed counts, shares peers only within one IP, local-only
# retrackers) and a working one passed. Set to False to stop HTTP(S) trackers being removed for it while re-checking.
HTTP_PEER_TEST_TRUSTED = True


def _peer_rule_applies(url):
    if not (HTTP_PEER_TEST_TRUSTED or str(url).startswith("udp")):
        return False
    alive = [f for f, ok in (FAMS.get(url) or {}).items() if ok]
    if len(alive) >= 2:
        # answering on both families: no removal for the peer test until each family has its own evidence (tracker.farted.net
        # was removed on its pre-split history 20 minutes after per-family testing started, though IPv4 passed)
        h = PEER_HIST_FAM.get(url) or {}
        if not all(len(h.get(f, [])) >= PEER_WINDOW // 2 for f in alive):
            return False
    return True


REMOVE_DAYS = 5  # Down (no answer) or Up/Bad (no or fake peers) this long and it's removed and banned for 30 days
UPBAD_DAYS = REMOVE_DAYS  # one clock for both
BAN_STEPS = (30, 90, None)  # ban days for a host's 1st, 2nd and 3rd+ removal (None: for good)
_DENY_FILE = "data/denylist.txt"
_DENY_LOCK = __import__("threading").Lock()  # the check loop adds bans while ingest lifts them: one change at a time


def _nt_ban_entries():
    """The denylist as (host, since, days): 'host' = for good (None, None); 'host <epoch>' = 30 days; 'host <epoch> <days>'."""
    try:
        lines = open(_DENY_FILE, encoding="utf-8").read().splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        p = ln.split()
        if not p or p[0].startswith("#"):
            continue
        if len(p) > 1 and p[1].isdigit():
            out.append((p[0].lower(), int(p[1]), int(p[2]) if len(p) > 2 and p[2].isdigit() else 30))
        else:
            out.append((p[0].lower(), None, None))
    return out


def _nt_ban_end(host, rec):
    """When the latest ban on a host this site removed runs out (inf: for good). With no ban line (lifted, or removed
    without a ban), its removal time."""
    ends = [float("inf") if since is None else since + days * 86400 for h, since, days in _nt_ban_entries() if h == host]
    return max(ends) if ends else int(rec.get("t") or 0)


def _nt_banned(host, now=None):
    """Is the host banned right now (a permanent entry, or a dated one that hasn't run out)?"""
    now = now or time()
    host = (host or "").lower()
    return any(h == host and (since is None or now - since <= days * 86400) for h, since, days in _nt_ban_entries())


BAD_BRIDGE = 12 * 3600  # an Up/Good spell shorter than this doesn't restart the Up/Bad clock


def _nt_upbad_days(url, now=None):
    """Days it's been Up/Bad for no peers or fake peers (a dead address doesn't count), or None. Counted from the start of
    the current bad stretch: recoveries under BAD_BRIDGE don't reset it, so briefly passing a test can't dodge removal."""
    s = LAST_STATE.get(url) or {}
    if not _peer_bad(s.get("st"), s.get("bad")):
        return None
    now = now or time()
    start = s.get("bad_since", s.get("since"))
    return (now - int(now if start is None else start)) / 86400.0


def _useless(st, bad):
    """Not working for anyone: down (not just from here: answering our test clients abroad isn't), or answering but
    handing out no peers or fake ones."""
    return (st == "down" and ELSEWHERE_TEXT not in (bad or [])) or _peer_bad(st, bad)


def _nt_useless_days(url, now=None):
    """Days it's been down or Up/Bad (no/fake peers) in one stretch, either way round (spells of working under
    BAD_BRIDGE don't break it), or None if it's working now. Closes the gap where 4.9 days down then 4.9 days Up/Bad
    never reached either 5-day clock."""
    s = LAST_STATE.get(url) or {}
    if not _useless(s.get("st"), s.get("bad")):
        return None
    now = now or time()
    start = s.get("useless_since", s.get("since"))
    return (now - int(now if start is None else start)) / 86400.0


def _upbad_reason(url, fake, span):
    """The removal reason for Up/Bad, worded from what the peer tests saw. (It says "(Up/Bad)" and "fake peers": the
    Removed page's details go by them, and records from before kind was stored (_removal_kind).)"""
    if not fake and PEER_OK.get(url) is None and _peer_na_failing(url):
        days = int((time() - PEER_LAST.get(url, time())) // 86400)
        return ("showed no peer sharing %s (Up/Bad): no conclusive peer test for %d days, only our first test client is ever "
                "answered" % (span, days))
    try:
        cause = "peers that can't exist, for a random torrent only this site knows" if fake else _peer_cause(url)
    except Exception:
        logger.exception("peer cause for %s", url)
        cause = None
    what = "returned fake peers" if fake else ("handed out unusable peers" if cause and cause.startswith("over IPv") else "handed out no peers")
    return "%s %s (Up/Bad)%s" % (what, span, ": " + cause if cause else "")


def _junk_broken_now(t):
    """What keeps it Up/Broken or Up/Junk right now, in a few words (for the 30-day removal), or None if neither."""
    url = t.url
    if PEER_FAILS.get(url, 0) >= PEER_FAIL_LIMIT or FAKE_FAILS.get(url, 0) >= PEER_FAIL_LIMIT:
        return None  # Up/Bad: the 5-day rules handle it
    df = FAM_FAILS.get(url) or {}
    if df.get("n", 0) >= PEER_FAIL_LIMIT:
        return "its IPv%s address is dead" % str(df.get("fam", "?"))[-1]
    if _split(url):
        return "its servers don't share swarms"
    f = _peer_fam_bad(url)
    if f:
        return "its IPv%s side doesn't share peers" % f[-1]
    if _dead_addrs(t):
        return "one of its addresses doesn't answer"
    if float(t.uptime or 0) - _nt_lat_penalty(_nt_lat_ms(t)) < 50:
        return "its score is under 50"
    return None


_ELSEWHERE_FILE = "data/elsewhere.json"
ELSEWHERE: dict = _url_store("ELSEWHERE", _ELSEWHERE_FILE, protocol=True)  # url -> last check answered only abroad
ELSEWHERE_TEXT = "it answers our test clients in other countries, not this site's server"


def _last_answer(t):
    """Its last answer to any of our checks: from this server, or only from our test clients in other countries (a tracker
    that answers those works for its users, and stays listed: user's call, 2026-10-12)."""
    return max(int(getattr(t, "last_uptime", 0) or 0), int(ELSEWHERE.get(t.url, 0) or 0))


def _answers_elsewhere_now(t):
    """Its latest check got no answer here, but an answer from our test clients abroad."""
    return getattr(t, "status", 1) == 0 and int(ELSEWHERE.get(t.url, 0) or 0) >= int(getattr(t, "last_downtime", 0) or 0) > 0


def _useless_reason(t, days):
    """The removal reason for a tracker that wasn't working for REMOVE_DAYS (down and Up/Bad on one clock): how much of
    it was down, and whether it was handing out usable peers when it answered. Peer tests don't run while it's down, so
    its peer record is still the one from before."""
    n = max(1, int(days * 86400 // Tracker.SLOT))
    h = [float(x) for x in list(getattr(t, "historic", None) or [])][-n:]
    down = round(100 * sum(1 for x in h if x < 1) / len(h)) if h else 0  # half slots: no answer here, only from elsewhere
    head = "not working for %d days" % int(days)
    fake = FAKE_FAILS.get(t.url, 0) >= PEER_FAIL_LIMIT
    no_peers = fake or PEER_FAILS.get(t.url, 0) >= PEER_FAIL_LIMIT
    dw = _DOWN_WORDS.get(_nt_down_label(DOWN_WHY.get(t.url))) if t.status == 0 else None
    if not no_peers:
        return "%s: no answer in %d%% of checks, and never back for 12 hours in a row%s" % (head, down, " (%s)" % dw if dw else "")
    try:
        cause = "peers that can't exist, for a random torrent only this site knows" if fake else _peer_cause(t.url)
    except Exception:
        logger.exception("peer cause for %s", t.url)
        cause = None
    return "%s: %sanswering without usable peers%s%s" % (head, "no answer in %d%% of checks, the rest " % down if down else "",
                                                           " (%s)" % cause if cause else "", "; down now (%s)" % dw if dw else "")


JUNK_DAYS = 30  # Up/Junk or Up/Broken this long and it's removed: long enough for overload to pass or an address to be fixed
JUNK_BRIDGE = 24 * 3600  # spells out of it shorter than this don't restart that count


def _broken(st, bad):
    """Up/Broken: its only faults are a dead IPv4/IPv6 address (or one of its addresses), one family not sharing peers or
    separate servers (the feed ladder: up_bad)."""
    return st == "up_bad" and bool(bad) and all("address is dead" in b or "side doesn't share peers" in b or "separate servers" in b
                                                or "published address" in b for b in bad)


def _poor(st, bad):
    """Up/Junk or Up/Broken: one 30-day clock for both, so flipping between them doesn't restart it."""
    return st == "up_junk" or _broken(st, bad)


def _nt_junk_days(url, now=None):
    """Days it's been Up/Junk or Up/Broken in one stretch (spells out of it under JUNK_BRIDGE don't break it), or None."""
    s = LAST_STATE.get(url) or {}
    if not _poor(s.get("st"), s.get("bad")):
        return None
    now = now or time()
    start = s.get("junk_since", s.get("since"))
    return (now - int(now if start is None else start)) / 86400.0


BAD_SHARE_DAYS, BAD_SHARE = 7, 0.8  # Up/Bad for 80% of the last 7 days is removed too, whatever its good spells


def _peer_bad(st, bad):
    """Up/Bad for no or fake peers, or down from here while answering abroad with the same fault (its peer test runs
    from there): the Up/Bad clocks and rules apply to both."""
    bad = bad or []
    return (st == "up_bad" or (st == "down" and ELSEWHERE_TEXT in bad)) and any("no peers" in b or "fake peers" in b for b in bad)


def _nt_bad_share(url, now=None):
    """Share of the last BAD_SHARE_DAYS it was Up/Bad for no or fake peers (closed spells in bad_log, plus the current one)."""
    s = LAST_STATE.get(url) or {}
    now = now or time()
    w0, span = now - BAD_SHARE_DAYS * 86400, BAD_SHARE_DAYS * 86400
    spells = [(max(int(b), w0), min(int(e), now)) for b, e in (s.get("bad_log") or [])]
    if _peer_bad(s.get("st"), s.get("bad")):
        spells.append((max(int(s.get("pb_since", s.get("since", now))), w0), now))
    # the union, so no moment counts twice (spells saved before pb_since could overlap: 'since' is the start of the
    # stored state, and Up/Broken is stored as up_bad too, so a tracker flipping between them logged the same hours again)
    tot, end = 0.0, w0
    for b, e in sorted(spells):
        b = max(b, end)
        if e > b:
            tot, end = tot + e - b, e
    return tot / span


def _bad_track(prev, st, now, bad=None):
    """The bad-stretch fields for a tracker's new state: bad_since (start of the stretch), bad_left (when it last
    stopped being Up/Bad, kept while a return within BAD_BRIDGE would continue the stretch) and bad_log (its closed
    Up/Bad spells over the last BAD_SHARE_DAYS)."""
    d = _bad_stretch(prev, st, now, bad)
    d.update(_stretch(prev, st, now, _poor, "junk", JUNK_BRIDGE, bad))
    d.update(_stretch(prev, st, now, _useless, "useless", BAD_BRIDGE, bad))
    prev = prev or {}
    log = [x for x in (prev.get("bad_log") or []) if now - x[1] <= BAD_SHARE_DAYS * 86400]
    was, bad_now = _peer_bad(prev.get("st"), prev.get("bad")), _peer_bad(st, bad)
    # pb_since: start of the current no/fake-peers spell itself (not 'since', which Up/Broken spells share: both are stored as up_bad)
    start = int(prev.get("pb_since", prev.get("since", now))) if was else int(now)
    if bad_now:
        d["pb_since"] = start
    elif was:
        log.append([max(start, max((int(x[1]) for x in log), default=start)), int(now)])
    if log:
        d["bad_log"] = log
    return d


def _bad_stretch(prev, st, now, bad=None):
    """The Up/Bad clock: only real no-peers or fake-peers spells (_peer_bad). The feed ladder also files Up/Broken under
    'up_bad', and counting that let a tracker that was Up/Broken for days be removed for 'no peers for 5 days' as soon
    as it failed the peer test."""
    return _stretch(prev, st, now, _peer_bad, "bad", BAD_BRIDGE, bad)


def _stretch(prev, st, now, state, key, bridge, bad=None):
    """<key>_since: start of the current stretch in `state` (a state name, or a predicate on (st, bad)), where spells out
    of it shorter than `bridge` don't break it; <key>_left: when it last left, kept while a return would continue it."""
    prev = prev or {}
    since_k, left_k = key + "_since", key + "_left"
    inside = state if callable(state) else (lambda s, b: s == state)
    was = inside(prev.get("st"), prev.get("bad"))
    start = prev.get(since_k)
    if start is None and was:
        start = prev.get("since")
    recent = prev.get(left_k) is not None and now - int(prev[left_k]) < bridge and start is not None
    if inside(st, bad):
        return {since_k: int(start) if (was or recent) and start is not None else now}
    if was:
        return {since_k: int(start if start is not None else now), left_k: now}
    if recent:
        return {since_k: int(start), left_k: int(prev[left_k])}
    return {}


_CLOSED_FILE = "data/closed.json"
CLOSED: dict = _url_store("CLOSED", _CLOSED_FILE, protocol=True)  # url -> {"why", "n"}: replies in a row saying it's private or whitelist-only
CLOSED_LIMIT = 3


def _nt_closed_reason(msg):
    """Why a tracker's own message means it can't be public, or None. Strong signals only."""
    m = str(msg or "").lower()
    if any(k in m for k in ("passkey", "authkey", "auth key")):
        return "a private tracker: it asks for a passkey"
    # not these: rate limits ("not authorized to announce more often than..."), blocked addresses ("IP not authorized") and
    # client allow-lists ("your client is not on the whitelist"); only a refusal about the torrent itself
    if any(k in m for k in ("rate", "often", "slow down", "too many", "limit", "wait", "interval")):
        return None
    torrent = any(k in m for k in ("info hash", "info_hash", "infohash", "torrent", "download"))
    if any(k in m for k in ("unregistered torrent", "torrent not registered", "not registered with this tracker")) or \
            (torrent and any(k in m for k in ("not authorized", "not authorised", "whitelist"))):
        return "it only serves its own torrents (a whitelist)"
    return None


def _closed_seen(url, msg):
    """Count a reply that says the tracker is private or whitelist-only; any other reply resets the count."""
    why = _nt_closed_reason(msg)
    cur = CLOSED.get(url)
    if why:
        CLOSED[url] = {"why": why, "n": (cur or {}).get("n", 0) + 1}
    elif cur is None:
        return
    else:
        CLOSED.pop(url)
    _jsave(CLOSED, _CLOSED_FILE)


def _ann_iv_set(url, iv):
    if ANN_IV.get(url) != iv:
        ANN_IV[url] = iv
        _jsave(ANN_IV, _ANN_IV_FILE)


_REGION_TS_FILE = "data/region_ts.json"  # {url: {region: [[ts, ms], ...]}}
REGION_SAMPLES: dict = _url_store("REGION_SAMPLES", _REGION_TS_FILE,
                                  check=lambda d: all(isinstance(v, dict) and all(isinstance(x, list) for x in v.values()) for v in d.values()))


def _region_set(url, d):
    """One figure per region: median of its last 12 samples (48 h), whichever server that region's exit was using."""
    now = int(time())
    per = REGION_SAMPLES.setdefault(url, {})
    for k, v in (d or {}).items():
        per.setdefault(k.split(":")[0].strip(), []).append([now, int(v)])
    for reg in list(per):
        per[reg] = [x for x in per[reg] if now - x[0] <= 172800][-12:]
        if not per[reg]:
            per.pop(reg)
    med = {reg: sorted(x[1] for x in ss)[len(ss) // 2] for reg, ss in per.items()}
    REGION_LAT[url] = {k: med[k] for k in sorted(med, key=lambda x: (x != "Oceania", x))}
    _jsave(REGION_LAT, _REGION_FILE)
    _jsave(REGION_SAMPLES, _REGION_TS_FILE)
    _lat_hist_add(url, now)


# Latency history for the tracker page: {url: {region: [[ts, ms], ...]}}, the region's current median
# at most once per LAT_HIST_STEP, kept LAT_HIST_DAYS. Seeded from the 48 h of samples above.
_LAT_HIST_FILE = "data/lat_hist.json"
LAT_HIST_STEP = 7200
LAT_HIST_DAYS = 30
LAT_HIST: dict = _url_store("LAT_HIST", _LAT_HIST_FILE)


def _lat_hist_add(url, now):
    per = LAT_HIST.get(url)
    seeded = per is None
    if seeded:  # first time: start from the recent samples
        per = LAT_HIST[url] = {reg: [[ts - ts % LAT_HIST_STEP, ms] for ts, ms in ss] for reg, ss in (REGION_SAMPLES.get(url) or {}).items()}
        for reg, ss in per.items():
            per[reg] = list({x[0]: x for x in ss}.values())
    # a new seed is saved too: kept only in memory until the next sample (2 h, or days for a tracker that's down), a
    # restart lost it, and samples older than the 48 h REGION_SAMPLES keeps couldn't be seeded again
    changed = seeded and bool(per)
    slot = now - now % LAT_HIST_STEP
    for reg, ms in (REGION_LAT.get(url) or {}).items():
        h = per.setdefault(reg, [])
        if h and h[-1][0] >= slot:
            continue
        h.append([slot, int(ms)])
        changed = True
    if changed:
        for u in list(LAT_HIST):  # prune old samples, and trackers removed from the list (nothing new for 30 days)
            p = LAT_HIST[u]
            for reg in list(p):
                p[reg] = [x for x in p[reg] if now - x[0] <= LAT_HIST_DAYS * 86400]
                if not p[reg]:
                    p.pop(reg)
            if not p:
                LAT_HIST.pop(u)
        _jsave(LAT_HIST, _LAT_HIST_FILE)


# Daily summary, kept forever (the rest of the history is rolling): {url: [[day, up %, slots, {region: ms}], ...]}.
# Worked out from historic (one value per 30-minute slot, the newest at the tracker's last record), so nothing is
# written per check, and days missed while the app was down are filled in later (up to the 30 days historic holds).
# A day is added once the tracker's history has moved past it. Latency is the median of that day's LAT_HIST values,
# each already a 48 h median: a typical figure, not that day's own median. Trackers removed from the list keep theirs.
_DAILY_FILE = "data/daily.json"
LAST_REC: dict = _url_store("LAST_REC")  # url -> time of its newest slot (in memory; after a restart, last_checked stands in)
_DAILY_SAVE: dict = {}  # "t": time of the last save, "dirty": unsaved days (recomputed from historic if lost)


DAILY: dict = _url_store("DAILY", _DAILY_FILE)  # an unreadable file is set aside, never overwritten


def _day(ts):
    from time import gmtime, strftime
    return strftime("%Y-%m-%d", gmtime(ts))


def daily_update(trackers, now=None):
    """Add each tracker's completed UTC days that DAILY doesn't have yet. Saves at most every 15 minutes."""
    now = int(now or time())
    for t in trackers:
        h = list(t.historic or [])
        newest = int(LAST_REC.get(t.url) or t.last_checked or 0) // Tracker.SLOT  # slot number of the newest value
        if not h or newest <= 0:
            continue
        cur = _day(newest * Tracker.SLOT)
        rows = DAILY.get(t.url) or []
        last = rows[-1][0] if rows else ""
        if last and last >= _day(newest * Tracker.SLOT - 86400):
            continue  # up to date: every day before the newest slot's is in
        days: dict = {}
        for p, v in enumerate(reversed(h)):
            d = _day((newest - p) * Tracker.SLOT)
            if d >= cur:
                continue  # the newest slot's day isn't over yet
            if d <= last:
                break
            c = days.setdefault(d, [0, 0])
            c[0] += 1 if float(v) > 0 else 0
            c[1] += 1
        if not days:
            continue
        lat = LAT_HIST.get(t.url) or {}
        for d in sorted(days):
            up, n = days[d]
            lm = {}
            for reg, ss in lat.items():
                v = sorted(ms for ts, ms in ss if _day(ts) == d)
                if v:
                    lm[reg] = v[len(v) // 2]
            rows.append([d, round(100.0 * up / n, 1), n, lm])
        DAILY[t.url] = rows
        _DAILY_SAVE["dirty"] = True
    if _DAILY_SAVE.get("dirty") and now - _DAILY_SAVE.get("t", 0) >= 900:
        _jsave(DAILY, _DAILY_FILE)
        _DAILY_SAVE.update(t=now, dirty=False)


_PSL2 = {"co.nz", "org.nz", "net.nz", "co.uk", "org.uk", "com.au", "net.au", "org.au", "co.jp", "com.br", "com.cn",
         "net.cn", "org.cn", "com.tr", "co.za", "com.ru", "co.in", "co.kr", "com.tw", "com.hk"}
_DDNS = {"duckdns.org", "ydns.eu", "ddnsfree.com", "ddns.net", "no-ip.org", "no-ip.com", "dynu.net", "kro.kr", "hopto.org",
         "zapto.org", "mooo.com", "eu.org", "github.io", "afraid.org", "dns.army", "linkpc.net", "servehttp.com",
         "sytes.net", "myftp.org", "freeddns.org", "dnsfor.me", "airdns.org"}


def _base_domain(host):
    p = (host or "").lower().strip(".").split(".")
    return ".".join(p[-3:]) if len(p) >= 3 and ".".join(p[-2:]) in _PSL2 else ".".join(p[-2:])


def _runs(seq, val):
    out, n = [], 0
    for s in seq:
        if s == val:
            n += 1
        elif n:
            out.append(n)
            n = 0
    if n:
        out.append(n)
    return out


def _nt_avail_stab(historic):
    """Recency-weighted availability and stability (each 0..1): the two factors of the score.
    Half-life 336 slots (7 days of 30-minute slots). stability = (1 - flip rate) squared."""
    seq = list(reversed(historic or []))  # newest first
    n = len(seq)
    weighted = total_w = flips_w = pairs_w = 0.0
    for age, s in enumerate(seq):
        w = 0.5 ** (age / 336.0)
        weighted += float(s) * w
        total_w += w
        if age + 1 < n:
            pairs_w += w
            if s != seq[age + 1]:
                flips_w += w
    availability = weighted / total_w if total_w else 0.0
    flip_rate = flips_w / pairs_w if pairs_w else 0.0
    return availability, (1.0 - flip_rate) ** 2


def _quality_cap(t):
    """The score cap a failed quality test puts on it, or None: 0 for fake peers or no peers handed out (N in its last
    PEER_WINDOW checks: not a usable tracker), 50 for a dead published family or any other Up/Broken (partly shares,
    split swarm, one address dead: still works for some)."""
    if FAKE_FAILS.get(t.url, 0) >= PEER_FAIL_LIMIT or PEER_FAILS.get(t.url, 0) >= PEER_FAIL_LIMIT:
        return 0
    if (FAM_FAILS.get(t.url) or {}).get("n", 0) >= PEER_FAIL_LIMIT:
        return 50
    if _peer_fam_bad(t.url) or _split(t.url) or _dead_addrs(t):
        return 50
    return None


def _stats(t):
    h = [int(x) for x in (t.historic or [])]
    w = h[-336:]
    st = {"days": round(len(h) * 0.5 / 24, 1)}
    if w:
        st["avail7"] = round(100.0 * sum(w) / len(w), 1)
        st["outages7"] = len(_runs(w, 0))
    if h:
        st["avail_all"] = round(100.0 * sum(h) / len(h), 1)
        _av, _sb = _nt_avail_stab(t.historic)
        st["avail_weighted"] = round(100.0 * _av, 1)
        st["stability"] = round(100.0 * _sb, 1)
        _base = 100.0 * _av * _sb
        st["base"] = round(_base, 1)
        st["base_r"] = int(_base + 0.5)  # rounded once from the real figure, same as the displayed score
        if len(h) < 336:
            st["ceiling_r"] = int(80.0 + 20.0 * len(h) / 336.0 + 0.5)
            st["ceiling"] = round(80.0 + 20.0 * len(h) / 336.0, 1)  # new-tracker ceiling, rises to 100 over 7 days
        _ms = _nt_lat_ms(t)
        _pen, _ivp = SCORE_PEN.get(t.url) or (_nt_lat_penalty(_ms), _nt_iv_penalty(t.url))  # as at its last score
        st["lat_ms"] = _ms
        st["lat_penalty"] = round(_pen, 2)
        st["iv_penalty"] = _ivp
        st["iv"] = ANN_IV.get(t.url)
        _top = min(_base, st.get("ceiling", 100.0))
        _start = min(st["base_r"], st.get("ceiling_r", 100))
        _cap = SCORE_CAP.get(t.url) if t.url in SCORE_PEN else None  # as at its last score, like the penalties
        if _cap is not None and max(0.0, _top - _pen - _ivp) > _cap:
            st["capped"], st["cap"] = True, int(_cap)  # a quality test holds it to this after the penalties come off
        # whole points for the page's breakdown: when the score is the start figure less the two penalties (not capped,
        # not saved before the interval changed), they're split so they add up to the shown score; each rounded alone
        # could be a point out (the raw floats showed as 1.2999999999999998 and 2.7)
        _drop = _start - int(float(t.uptime or 0) + 0.5)
        st["iv_pen_r"], st["lat_pen_r"] = int(_ivp + 0.5), int(_pen + 0.5)
        if not st.get("capped") and abs(max(0.0, _top - _pen - _ivp) - float(t.uptime or 0)) <= 1.0 and _drop >= 0:
            st["iv_pen_r"] = min(st["iv_pen_r"], _drop) if _ivp else 0
            st["lat_pen_r"] = _drop - st["iv_pen_r"]
        r = _runs(h, 0)
        st["longest_h"] = max(r) * 0.5 if r else 0
    ph = PEER_HIST.get(t.url)
    if ph:
        st["peer"] = f"{sum(ph)}/{len(ph)}"
    st["ann_iv"] = ANN_IV.get(t.url)
    return st


def _attach_extras(trackers):
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    seen_ip, seen_dom = {}, {}
    for t in trackers:
        u = t.url
        find(u)
        cf = any("cloudflare" in str(n).lower() for n in (t.networks or []))
        ri = getattr(t, "recent_ips", None) or {}
        ips = set(t.ips or []) | set(ri.keys() if isinstance(ri, dict) else ri)
        if not cf:  # anycast CDN IPs are shared by unrelated sites
            for ip in ips:
                if ip in seen_ip:
                    parent[find(u)] = find(seen_ip[ip])
                else:
                    seen_ip[ip] = u
        d = _base_domain(t.host)
        if d and d not in _DDNS:
            if d in seen_dom:
                parent[find(u)] = find(seen_dom[d])
            else:
                seen_dom[d] = u
    for a, b in _same_instance(trackers):  # the same running tracker under two names (its own stats say so)
        parent[find(a)] = find(b)
    groups = {}
    for t in trackers:
        groups.setdefault(find(t.url), []).append(t.url)
    for t in trackers:
        t.region_lat = REGION_LAT.get(t.url)
        if t.latency and _nt_region_avg(t.url):
            t.latency = _nt_region_avg(t.url)
        t.stats = _stats(t)
        t.group_id = find(t.url)
        t.operator_peers = sorted(x for x in groups[t.group_id] if x != t.url)
    return trackers


# ---- event feed: state changes, newest last (last 500) ----
_EVENTS_FILE = "data/events.json"
_LAST_STATE_FILE = "data/last_state.json"
_ev = _jload(_EVENTS_FILE)
EVENTS: list = _ev if isinstance(_ev, list) else []
LAST_STATE: dict = _url_store("LAST_STATE", _LAST_STATE_FILE)

# ---- removed trackers, kept for good so their page can say what happened: {host: {url, t, reason, added, country, network}} ----
_REMOVED_FILE = "data/removed.json"
_rm = _jload(_REMOVED_FILE)
REMOVED: dict = _rm if isinstance(_rm, dict) else {}


def _nt_removals(rec):
    """Removals that count towards a longer ban. One marked as our own fault (nt-admin reinstate) doesn't, for this host
    or for its sister names, until the record is deleted when it's listed again."""
    rec = rec or {}
    return max(0, int(rec.get("count", 1) or 0) - (1 if rec.get("fault") else 0))


def _removed_add(t, reason, now=None, kind=None):
    host = (t.host or "").lower()
    if not host:
        return
    if CLOSED.pop(t.url, None) is not None:
        _jsave(CLOSED, _CLOSED_FILE)
    prev = REMOVED.get(host)
    hist = "".join("1" if float(x) >= 1 else ("h" if float(x) > 0 else "0") for x in list(getattr(t, "historic", None) or [])[-336:])
    REMOVED[host] = {"url": t.url, "t": int(now or time()), "reason": reason, "added": int(t.added or 0),
                     "country": (t.countries or [""])[0], "network": (t.networks or [""])[0],
                     "count": (_nt_removals(prev) if prev else 0) + 1,  # removals so far, for longer bans
                     "ips": sorted(set(getattr(t, "ips", None) or []) | set((getattr(t, "recent_ips", None) or {}).keys())),
                     "hist": hist}  # its last week of uptime, restored if it's reinstated
    if kind:
        REMOVED[host]["kind"] = kind  # which rule (_removal_kind)
    if getattr(t, "last_uptime", None):
        REMOVED[host]["last_up"] = int(t.last_uptime)
    try:  # what the checks saw, kept for its Removed page: the stores can be cleared or overwritten later
        REMOVED[host]["detail"], REMOVED[host]["fix"] = _removal_detail(REMOVED[host])
    except Exception:
        logger.exception("removal detail for %s", host)
    _jsave(REMOVED, _REMOVED_FILE)


# ---- the tracker's own stats: once a day each listed, up tracker's public stats page is read (scraper.fetch_stats) and
# kept for its page and API, as reported, not measured. A tracker that publishes none (or stops: 3 failed days in a row)
# is asked again only after 30 days, not every day. This server's own tracker is read on loopback. ----
_REPSTATS_FILE = "data/repstats.json"
# url -> {"t": when it was last asked, "next": when to read it next, "fails": failed reads in a row, "ok": it has published stats,
#         "kind": the software (scraper.parse_stats), "path": the stats path that answered, "hist": [{"t": when, figure: count, ...}, ...] (the last 31 days)}
REPSTATS: dict = _url_store("REPSTATS", _REPSTATS_FILE, protocol=True)
STATS_EVERY = 24 * 3600
STATS_RETRY = 30 * 24 * 3600  # publishes none, or stopped: asked again this much later
STATS_FAILS = 3  # failed days in a row before one that published stats is asked only every STATS_RETRY
STATS_GAP = 600  # one read at a time, this far apart
STATS_KEEP = 31 * 24 * 3600
_STATS_NEXT = [time() + 600]  # nothing in the first 10 minutes after a start
STATS_PROBE_V = 3  # 2: every path in STATS_PATHS, 3: and STATS_PORTS; a "none" found by an older probe is asked again now


def _stats_local(t):
    """The tracker runs on this server (every address it publishes is ours): its stats are read on loopback."""
    ips = list(t.ips or [])
    return bool(ips) and all(scraper._is_ours(ip) for ip in ips)


def stats_force(url):
    """Check again now (once an hour per tracker, ntextra._recheck): its stats are read at the next free slot, every path
    and port again, so an operator who has just turned a stats page on doesn't wait out a 30-day retry."""
    rec = REPSTATS.setdefault(url, {})
    rec["next"], rec["force"] = 0, True
    _jsave(REPSTATS, _REPSTATS_FILE)


def stats_due(trackers, now=None):
    """From the check loop: read the next listed, up tracker whose stats are due, at most one per STATS_GAP."""
    now = int(now or time())
    if now < _STATS_NEXT[0]:
        return
    def nxt(url):
        rec = REPSTATS.get(url) or {}
        return 0 if not rec.get("ok") and int(rec.get("v") or 1) < STATS_PROBE_V else int(rec.get("next") or 0)
    due = sorted((nxt(t.url), t.url, t) for t in trackers if t.status == 1 and nxt(t.url) <= now)
    if not due:
        return
    _STATS_NEXT[0] = now + STATS_GAP
    stats_read(due[0][2], now)


def stats_read(t, now=None):
    now = int(now or time())
    rec0 = REPSTATS.get(t.url) or {}
    # the path that worked before, while it's still answering daily; a 30-day retry looks at every path again
    path = rec0.get("path") if int(rec0.get("fails") or 0) < STATS_FAILS and not rec0.get("force") else None
    try:
        # never another port of a CDN-fronted tracker (that's the CDN, not the tracker)
        cdn = any("cloudflare" in str(n).lower() for n in (getattr(t, "networks", None) or []))
        got = scraper.fetch_stats(t.url, local=_stats_local(t), path=path, ports=not cdn)
    except Exception as e:
        logger.info("Stats of %s: none (%s)", t.url, type(e).__name__)
        got = None
    if got is None and not _monitor_online():
        return  # our own outage: nothing recorded, it stays due
    rec = REPSTATS.setdefault(t.url, {})
    rec["t"], rec["v"] = now, STATS_PROBE_V  # when it was last asked (whatever the answer), and by which probe
    rec.pop("force", None)
    if got:
        kind, fig, rec["path"] = got
        fig = dict(fig)
        # which running instance answered (opentracker): its id, and when it started (to the second, from its uptime)
        rec["id"], rec["start"] = fig.pop("tracker_id", None), (now - fig["uptime_s"]) if "uptime_s" in fig else None
        hist = [h for h in rec.get("hist", []) if now - int(h.get("t", 0)) <= STATS_KEEP] + [dict(fig, t=now)]
        rec.update(kind=kind, ok=True, fails=0, next=now + STATS_EVERY, hist=hist)
        logger.info("Stats of %s: %s torrents, %s peers (%s)", t.url, fig.get("torrents", "-"), fig.get("peers", "-"), kind)
    else:
        rec["fails"] = int(rec.get("fails", 0)) + 1
        again = rec.get("ok") and rec["fails"] < STATS_FAILS
        rec["next"] = now + (STATS_EVERY if again else STATS_RETRY)
        logger.info("Stats of %s: none published, asked again in %d days", t.url, 1 if again else STATS_RETRY // 86400)
    _jsave(REPSTATS, _REPSTATS_FILE)


STATS_SAME_START = 60  # two names whose instance has the same id and started within this many seconds are one tracker
STATS_FRESH = 3 * 24 * 3600


def _same_instance(trackers, now=None):
    """Pairs of listed trackers whose own stats show one running instance: the same opentracker tracker_id (random at
    its start) and the same start time (from its uptime), from readings under 3 days old. Two unrelated instances
    would have to draw the same 32-bit id and start in the same minute."""
    now = int(now or time())
    seen, pairs = [], []
    for t in trackers:
        rec = REPSTATS.get(t.url) or {}
        hist = rec.get("hist") or []
        if rec.get("id") is None or rec.get("start") is None or not hist or now - int(hist[-1]["t"]) > STATS_FRESH:
            continue
        for u, i, s in seen:
            if i == rec["id"] and abs(s - rec["start"]) <= STATS_SAME_START:
                pairs.append((u, t.url))
        seen.append((t.url, rec["id"], rec["start"]))
    return pairs


# ---- removed trackers tested again: once a day while the ban runs, the site's own checks are run on it and what they see
# is kept as REMOVED[host]["retest"] for its Removed page, so its operator sees what's wrong now (and what to fix), also
# for removals from before their evidence was kept. It never changes the ban, the record's reason or evidence, a listing,
# or any tracker's check records. ----
RETEST_EVERY = 24 * 3600  # each banned tracker at most once a day
RETEST_GAP = 300  # one retest at a time, this far apart (each takes as long as a check)
_RETEST_NEXT = [time() + 600]  # nothing in the first 10 minutes after a start: a deploy doesn't fire a burst
_RTT_KEYS = ("profile", "probe_port", "probe", "probe_extra", "family_extra", "ms")


def _retest_candidates(listed_hosts, now):
    """Hosts due a retest: a dated ban still running, not listed now, not removed by our own fault. Those with no evidence
    from their removal come first, then the longest untested."""
    out = []
    for host, rec in list(REMOVED.items()):
        if not isinstance(rec, dict) or rec.get("fault") or host in listed_hosts or not rec.get("url"):
            continue
        end = _nt_ban_end(host, rec)
        if end == float("inf") or end <= now:
            continue
        last = int((rec.get("retest") or {}).get("t") or 0)
        if now - last < RETEST_EVERY:
            continue
        out.append((bool(rec.get("detail")), last, host))
    return [h for _, _, h in sorted(out)]


def removed_retest_due(trackers, now=None):
    """From the check loop: retest the next banned tracker that's due, at most one per RETEST_GAP."""
    now = int(now or time())
    if now < _RETEST_NEXT[0]:
        return
    _RETEST_NEXT[0] = now + RETEST_GAP
    due = _retest_candidates({(t.host or "").lower() for t in trackers}, now)
    if not due:
        return
    host = due[0]
    res = removed_retest(host)
    rec = REMOVED.get(host)
    if res is None or rec is None:  # our own fault (offline, our DNS): nothing kept, tried again later
        logger.info("Retest of removed %s: no verdict (our side)", host)
        return
    rec["retest"] = res
    _jsave(REMOVED, _REMOVED_FILE)
    logger.info("Retested removed %s: %s", host, "works now" if res["works"] else (res["detail"] or ["-"])[0])


def removed_retest(host, now=None):
    """Run the site's checks on a removed tracker: {"t", "detail", "fix", "works"}, or None when the fault is ours. The
    scraper's per-check state is put back afterwards, and none of the check records are written."""
    rec = REMOVED.get(host) or {}
    saved = {k: getattr(scraper.rtt, k, None) for k in _RTT_KEYS}
    fs = _FAILSTREAK[0]
    try:
        scraper.new_client()
        out = _retest(host, rec.get("url") or "", str(rec.get("reason") or "").lower())
    except Exception:
        logger.exception("retest of removed %s", host)
        out = None
    finally:
        for k, v in saved.items():
            setattr(scraper.rtt, k, v)
        _FAILSTREAK[0] = fs
    if out is not None:
        out["t"] = int(now or time())
    return out


def _retest(host, url, why):
    p = parse.urlparse(url)
    udp = p.scheme == "udp"
    port = p.port or (443 if p.scheme == "https" else 80)
    fams = {}
    for fam, name in ((socket.AF_INET, "v4"), (socket.AF_INET6, "v6")):
        try:
            ai = socket.getaddrinfo(p.hostname, port, fam, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM)
        except OSError:
            continue
        ips = list(dict.fromkeys(a[4][0] for a in ai))
        if ips:
            fams[name] = ips
    if not fams:
        if _nt_public_dns_has(host) or not _monitor_online():
            return None  # it resolves elsewhere, or we're offline: our fault
        return {"detail": ["Its name doesn't resolve to any address: there's no A or AAAA record for %s." % host],
                "fix": "down-dns", "works": False}
    public = {f: [ip for ip in ips if scraper.ip_is_public(ip)] for f, ips in fams.items()}
    if not any(public.values()):
        return {"detail": ["Its name points only to private addresses (%s), which this site never connects to: it needs a "
                           "public address." % ", ".join(ip for ips in fams.values() for ip in ips)],
                "fix": "down-dns", "works": False}
    res = {}
    for f, ips in public.items():
        if ips:
            res[f] = []
            for _ in range(2):
                ok = scraper.peer_probe_family(url, f)
                res[f].append((ok, dict(getattr(scraper.rtt, "family_extra", None) or {})))
    answered = {f: any(ok is not None or ex.get("fam") or ex.get("exit_blocked") for ok, ex in r) for f, r in res.items()}
    if not any(answered.values()):
        try:
            (scraper.announce_udp if udp else scraper.announce_http)(url)
            err = None
        except Exception as e:
            err = str(e)
        if err is not None:
            if not _monitor_online():
                return None
            closed = _nt_closed_reason(err)
            if closed:
                return {"detail": ["Its reply: \u201c%s\u201d" % err[:200], "That means %s%s. A public list can only use "
                                   "trackers that accept any torrent, so that's a choice, not a fault."
                                   % ("it's " if closed.startswith("a ") else "", closed)],
                        "fix": None, "works": False}
            fix = FIX_DOWN.get(_nt_down_label(err), "down")
            if _nt_reachable_elsewhere(url):
                return {"detail": ["It doesn't answer this site's server, but it does answer our test clients in other "
                                   "countries: it may be blocking this site, or the route from here is broken. The error "
                                   "here: %s" % err[:200],
                                   "A tracker that answers them can be listed: press Check again now on this page. It's "
                                   "shown as Down from NZ, and its peer test runs from those test clients."],
                        "fix": fix, "works": False}
            return {"detail": ["It didn't answer: %s" % err[:200]], "fix": fix, "works": False}
        answered = {f: True for f in res}  # its main announce worked, though the family tests couldn't register
    detail, fixes = [], []
    for f, r in res.items():
        lab = "IPv%s" % f[-1]
        if not answered.get(f):
            detail.append("%s: its address%s %s didn't answer." % (lab, "es" if len(public[f]) > 1 else "", ", ".join(public[f])))
            fixes.append("dead-address")
            continue
        oks = [ok for ok, _ in r if ok is not None]
        if not oks:
            if any(ex.get("exit_blocked") for _, ex in r):
                detail.append("%s: it answers this site's server, but not our test clients in other countries, so the peer "
                              "test couldn't run." % lab)
            else:
                detail.append("%s: it answered, but the peer test couldn't run." % lab)
            continue
        seen = next((ex.get("seen") for ok, ex in reversed(r) if ok is False and ex.get("seen")), None) or \
            next((ex.get("seen") for ok, ex in reversed(r) if ex.get("seen")), None)
        n_ok = sum(1 for ok in oks if ok)
        verdict = ("passed %d of %d" if n_ok == len(oks) else "failed %d of %d" if n_ok == 0 else "passed only %d of %d") % (
            n_ok if n_ok else len(oks), len(oks))
        detail.append("%s, peer test %s%s." % (lab, verdict, ": " + _seen_sentence(seen) if seen else ""))
        if seen and seen.get("a") in ("private", "other") and seen.get("a_ip"):
            fixes.append("hidden-address")
        elif seen and seen.get("foreign"):
            fixes.append("fake-peers")
        elif n_ok < len(oks):
            fixes.append("split-swarm" if seen and seen.get("self") else "no-peers")
    works = all(answered.get(f) for f in res) and all(
        ok is True and not (ex.get("foreign") or (ex.get("seen") or {}).get("foreign")) for r in res.values() for ok, ex in r)
    if works:
        if why.startswith("too unreliable") or "don't share swarms" in why or "split" in why:
            detail.append("It works right now, but it was removed for %s: one check can't show that's fixed." % (
                "dropping out too often" if why.startswith("too unreliable") else "separate servers that rarely share peers"))
        detail.append("It works now: press Check again now on this page to get it listed again.")
    order = ("hidden-address", "fake-peers", "split-swarm", "no-peers", "dead-address")
    fix = None if works else next((x for x in order if x in fixes), None)
    if not works:  # what it says with its answers ("info hash is not authorized"...): often the whole story
        msg = _retest_message(url, udp)
        if msg:
            detail.insert(0, "Its reply says: \u201c%s\u201d" % msg[:200])
            closed = _nt_closed_reason(msg)
            if closed:
                detail.append("That means %s%s. A public list can only use trackers that accept any torrent, so that's a "
                              "choice, not a fault." % ("it's " if closed.startswith("a ") else "", closed))
                fix = None
    return {"detail": detail, "fix": fix, "works": works}


def _retest_message(url, udp):
    """The 'warning message' in a plain announce's reply, or None."""
    try:
        r = (scraper.announce_udp if udp else scraper.announce_http)(url)
    except Exception:
        return None
    r = r[0] if isinstance(r, tuple) else r
    m = r.get("warning message") if isinstance(r, dict) else None
    return (m.decode("utf8", "replace") if isinstance(m, bytes) else str(m)) if m else None


_CDN_WORDS = ("cloudflare", "akamai", "fastly", "cloudfront", "amazon.com", "google", "microsoft", "incapsula", "imperva", "sucuri")


def _nt_ip_key(ip):
    """What identifies a server for a ban: an IPv4 address exactly, an IPv6 address by its /64 (a server's IPv6 block:
    picking another address in it takes seconds). Any spelling of an address gives the same key."""
    import ipaddress
    try:
        a = ipaddress.ip_address(str(ip).strip("[]"))
    except ValueError:
        return None
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    if a.version == 6:
        return str(ipaddress.ip_network(f"{a}/64", strict=False))
    return str(a)


def _nt_ip_keys(ips):
    return {k for k in (_nt_ip_key(x) for x in (ips or [])) if k}


def _nt_ban_ips(ips, skip_host=None, listed_ips=()):
    """The banned tracker (removed by this site, ban still running) that shares one of these addresses, or None.
    Addresses of CDNs and shared front ends are never treated as banned (thousands of unrelated sites share them), nor
    addresses a listed tracker still uses."""
    from newtrackon import ntextra
    ips = _nt_ip_keys(ips) - _nt_ip_keys(listed_ips)
    if not ips:
        return None
    for host, r in REMOVED.items():
        if host == skip_host or not r.get("ips") or r.get("fault"):  # our own fault: no ban to share
            continue
        if any(w in str(r.get("network") or "").lower() for w in _CDN_WORDS):
            continue
        if ips & _nt_ip_keys(r["ips"]):
            b = ntextra._ban(host)
            if b and b["active"]:
                return host
    return None


def _event(url, kind, text):
    from urllib.parse import urlparse as _up
    EVENTS.append({"t": int(time()), "url": url, "host": _up(url).hostname or url, "type": kind, "text": text})
    del EVENTS[:-500]
    _jsave(EVENTS, _EVENTS_FILE)
    logger.info("EVENT %s %s %s", kind, url, text)
    _notify(EVENTS[-1])


# ---- Telegram alerts for chosen trackers / event types (config: data/notify.json, re-read on every event) ----
_NOTIFY_FILE = "data/notify.json"
_NT_ICON = {"down": "\U0001F534", "up": "\U0001F7E2", "good": "\U0001F7E2", "bad": "\U0001F7E0", "family": "\U0001F7E0",
            "added": "\U0001F195", "removed": "\U0001F5D1"}


def _notify(ev):
    try:
        with open(_NOTIFY_FILE) as f:
            cfg = _json.load(f)
    except Exception:
        return
    tg = cfg.get("telegram") or {}
    if not tg.get("token") or not tg.get("chat_id"):
        return
    trs = [str(t).lower() for t in cfg.get("trackers", ["*"])]
    if "*" not in trs and not any(t in ev["url"].lower() for t in trs):
        return
    if ev["type"] not in cfg.get("types", list(_NT_ICON)):
        return
    text = f'{_NT_ICON.get(ev["type"], "*")} {ev["host"]} {ev["text"]}\n{ev["url"]}'
    fix = _nt_fix_for_event(ev)
    if fix:
        text += f"\nHow to fix: https://newtrackon.co.nz/fix#{fix}"

    def send():
        import urllib.parse
        import urllib.request
        try:
            data = urllib.parse.urlencode({"chat_id": tg["chat_id"], "text": text, "disable_web_page_preview": "true"}).encode()
            urllib.request.urlopen(f'https://api.telegram.org/bot{tg["token"]}/sendMessage', data=data, timeout=15).read()
        except Exception as e:
            logger.warning("telegram notify failed: %s", type(e).__name__)

    __import__("threading").Thread(target=send, daemon=True).start()


# --- nt: latency column = mean of region medians; latency penalty on score ---
def _nt_region_avg(url):
    d = REGION_LAT.get(url) or {}
    v = [int(x) for x in d.values() if isinstance(x, (int, float))]
    return round(sum(v) / len(v)) if len(v) >= 2 else None


def _nt_lat_ms(t):
    """The latency the score and status go by: the average across regions, or while fewer than 2 regions have a recent
    figure, the one shown (from this site's server). Before 2026-10-17 the penalty fell to none then: ibksturm, at
    1002 ms with only Europe measured, scored 98."""
    return _nt_region_avg(t.url) or getattr(t, "latency", None) or None


IV_OK = (900, 10800)  # announce intervals from 15 minutes to 3 hours cost nothing
IV_WORST = (120, 86400)  # at 2 minutes or less, or 24 hours or more, the full IV_MAX_PENALTY
IV_MAX_PENALTY = 5.0


def _nt_iv_penalty(url):
    """Points off the score for an announce interval outside 15 min - 3 h, on a smooth (logarithmic) scale up to 5 at
    2 min or 24 h, so a few seconds either side of a limit doesn't matter. Like the latency penalty it lowers the score,
    but the status ladders add it back, so it never makes a tracker look Unreliable."""
    import math
    iv = ANN_IV.get(url)
    if not isinstance(iv, int) or iv <= 0:
        return 0.0
    lo, hi = IV_OK
    if iv < lo:
        frac = math.log(lo / iv) / math.log(lo / IV_WORST[0])
    elif iv > hi:
        frac = math.log(iv / hi) / math.log(IV_WORST[1] / hi)
    else:
        return 0.0
    return round(IV_MAX_PENALTY * min(1.0, frac), 1)


LAT_PEN_MAX = 45.0  # under 50 would make a slow tracker Up/Junk (and removed after 30 days) for latency alone


def _nt_lat_penalty(ms):
    # 0.04/ms over 150 ms (-6 at 300 ms), 0.06/ms over 300 ms (-18 at 500 ms), capped at 45 (about 950 ms). Steeper since
    # 2026-10-17 (was 0.02/ms up to 1 s, max 40): slow trackers keep timing out in real clients (qBittorrent), so a
    # reliable 400 ms tracker now drops under 90, off the clean list (user's call)
    if not ms or ms <= 150:
        return 0.0
    if ms <= 300:
        return (ms - 150) * 0.04
    return min(LAT_PEN_MAX, 6.0 + (ms - 300) * 0.06)


_nt_orig_uu = Tracker.update_uptime


def _nt_uu(self, *a, **k):
    r = _nt_orig_uu(self, *a, **k)
    self._nt_base = self.uptime  # reliability score before the latency penalty (used for premium checks)
    try:
        lp, ip = _nt_lat_penalty(_nt_lat_ms(self)), _nt_iv_penalty(self.url)
        SCORE_PEN[self.url] = [round(lp, 3), ip]
        pre = self.__dict__.pop("_nt_uncapped", self.uptime)  # before any quality-test cap
        cap = _quality_cap(self)
        if cap is None:
            SCORE_CAP.pop(self.url, None)
        else:
            SCORE_CAP[self.url] = cap
        if self.uptime:  # penalties first, then the cap: a capped tracker with a latency penalty showed 50 - 21 = 29
            self.uptime = max(0.0, float(pre) - lp - ip)  # (ibksturm.synology.me), now min(98 - 21, 50) = 50
            if cap is not None:
                self.uptime = min(self.uptime, cap)
    except Exception:
        pass
    return r


Tracker.update_uptime = _nt_uu


def rescore_all(trackers):
    """Work out every tracker's score again from what's stored (history, latency, caps), without the removal rules: run
    at start, so a change to the score rules shows at once instead of at each tracker's next check (up to 4 h later). It
    left Up/Broken trackers at 100 and ibksturm's 1002 ms with no latency penalty after the 2026-10-17 deploy.
    Returns the trackers whose score changed."""
    changed = []
    for t in trackers:
        old = t.uptime
        t._nt_no_removal = True
        try:
            t.update_uptime()
        except Exception:
            logger.exception("rescoring %s", t.url)
            continue
        finally:
            t._nt_no_removal = False
        if t.uptime != old:
            changed.append(t)
    return changed


# The status rule: the single source for the tracker page, the API, the main table and the event feed.
BAD_TEXT = {"no_peers": "hands out no peers (3+ of its last 6 peer tests failed)",
            "fake_peers": "returns fake peers (3+ of its last 6 checks)",
            "split_swarm": "runs separate servers that don't share swarms (clients only meet peers on the same server)"}
PARTIAL = ("dead_ipv", "nopeers_ipv", "split_swarm", "dead_addr")  # faults that leave it useful to some clients: Up/Broken
ADDR_DEAD_FAILS = 3  # an address that failed this many tries in a row, with no answer in the last hour, is dead
_FAM_HERE = [0.0, set()]  # (when worked out, {False, True}: the families, by "is IPv6", any tracker answered here in the last hour)


def _fams_here(now):
    """The IP families this server reaches at all: some tracker answered on it in the last hour. Without IPv6 here, every
    IPv6 address would look dead."""
    if now - _FAM_HERE[0] > 60:
        fams = set()
        for h in list(scraper.ADDR_HEALTH.values()):
            for ip, e in list(h.items()):
                if now - int(e.get("ok") or 0) <= 3600:
                    fams.add(":" in ip)
            if len(fams) == 2:
                break
        _FAM_HERE[0], _FAM_HERE[1] = now, fams
    return _FAM_HERE[1]


def _dead_addrs(t, now=None):
    """Its published addresses (DNS records) that don't answer while another one does: every client whose lookup picks
    one fails (user's call 2026-10-17: any such record makes it Up/Broken, out of the clean lists). A family confirmed
    dead is the dead-family rule's, so isn't counted here twice."""
    from urllib.parse import urlparse
    try:
        p = urlparse(t.url)
        port = p.port or (443 if p.scheme == "https" else 80)
        h = scraper.ADDR_HEALTH.get(scraper._addr_key(p.hostname, port)) or {}
    except (ValueError, AttributeError):
        return []
    now = now or time()
    seen = {ip: h[ip] for ip in (getattr(t, "ips", None) or []) if ip in h}
    dead = [ip for ip, e in seen.items() if int(e.get("fails", 0)) >= ADDR_DEAD_FAILS and now - int(e.get("ok") or 0) > 3600]
    if not dead or not any(not e.get("fails") and e.get("ok") for ip, e in seen.items() if ip not in dead):
        return []  # none dead, or none answering: that's down, not one bad record
    df = FAM_FAILS.get(t.url) or {}
    gone = str(df.get("fam", ""))[-1:] if df.get("n", 0) >= PEER_FAIL_LIMIT else ""
    here = _fams_here(now)
    return sorted((ip for ip in dead if (":" in ip) in here and ("6" if ":" in ip else "4") != gone), key=lambda x: (":" in x, x))


def _bad_text(code, t=None):
    if code == "answers_elsewhere":
        return ELSEWHERE_TEXT
    if code == "dead_addr":
        ips = _dead_addrs(t) if t is not None else []
        return ("its published address%s %s %s answer (it answers on its others)"
                % ("es" if len(ips) > 1 else "", ", ".join(ips) or "?", "don't" if len(ips) > 1 else "doesn't"))
    if code.startswith("dead_ipv"):
        return f"its published IPv{code[-1]} address is dead"
    if code.startswith("nopeers_ipv"):
        return f"its IPv{code[-1]} side doesn't share peers (3+ of its last 6 IPv{code[-1]} peer tests failed)"
    return BAD_TEXT[code]


def _reliable_score(t, ms, margin=0):
    """Reliability (availability x stability, before the latency penalty) of 90 or more (90 - margin)."""
    try:
        a, s = _nt_avail_stab(t.historic)
        return round(a * s * 100) >= 90 - margin
    except Exception:
        return round(float(t.uptime or 0) + _nt_lat_penalty(ms)) >= 90 - margin


def status_rule(t, pst=None):
    """(state, problem codes) for a tracker: down, up_bad, up_broken, up_junk, up_new, up_slow, up_unreliable or up_good.
    pst is the state it had before (the event feed passes it): borderline thresholds then lean towards staying put, so
    the feed doesn't flap. Without it this is the page's view; with it, the feed's. The tracker page, the API, the main
    table and the event feed all use this: there's no other copy of the rule."""
    if t.status != 1:
        if not _answers_elsewhere_now(t):
            return "down", []
        # down from here but answering our test clients abroad: shown as "Down from NZ"; its peer test runs from abroad
        codes = ["answers_elsewhere"]
        if PEER_FAILS.get(t.url, 0) >= PEER_FAIL_LIMIT:
            codes.append("no_peers")
        if FAKE_FAILS.get(t.url, 0) >= PEER_FAIL_LIMIT:
            codes.append("fake_peers")
        return "down", codes
    url = t.url
    bad = []
    peer_fail = PEER_FAILS.get(url, 0) >= PEER_FAIL_LIMIT
    if peer_fail:
        bad.append("no_peers")
    if FAKE_FAILS.get(url, 0) >= PEER_FAIL_LIMIT:
        bad.append("fake_peers")
    df = FAM_FAILS.get(url) or {}
    if df.get("n", 0) >= PEER_FAIL_LIMIT:
        bad.append("dead_ipv" + str(df.get("fam", "?"))[-1])
    pfb = _peer_fam_bad(url) if not peer_fail else None
    if pfb:
        bad.append("nopeers_ipv" + pfb[-1])  # one family doesn't share peers, the other does
    if not peer_fail and _split(url):
        bad.append("split_swarm")  # separate servers not sharing swarms: works for clients on the same one
    if _dead_addrs(t):
        bad.append("dead_addr")  # a DNS record pointing at an address that doesn't answer, while another does
    if bad:
        return ("up_broken" if all(x.startswith(PARTIAL) for x in bad) else "up_bad"), bad
    sc = round(float(t.uptime or 0) + _nt_iv_penalty(url))  # the interval penalty is only for ranking, not the status
    avg = _nt_region_avg(url)
    if sc < (52 if pst == "up_junk" else 50):
        return "up_junk", bad
    if avg is None and _nt_is_new(t, sc, 0):  # just added: no real latency yet
        return "up_new", bad
    ms = avg or t.latency or 0
    if ms >= (290 if pst == "up_slow" else 300) and _reliable_score(t, ms, 1 if pst == "up_slow" else 0):
        return "up_slow", bad  # slow only if otherwise reliable; if not, it falls through to Up/Unreliable
    hi = 91 if pst == "up_unreliable" else 90
    if sc < hi:
        if _nt_is_new(t, sc, ms):
            return "up_new", bad
        # under 90 only because of the latency penalty (reliability 90+): latency is the reason, not missed checks
        if (avg or 0) >= 200 and round(float(t.uptime or 0) + _nt_iv_penalty(url) + _nt_lat_penalty(avg)) >= hi:
            return "up_slow", bad
        return "up_unreliable", bad
    return "up_good", bad


def feed_state(t, pst=None):
    """The rule as the event feed and LAST_STATE store it: Up/Broken is filed under 'up_bad' with its problem texts
    (_nt_bad_lbl and _broken() tell them apart) and Up/New under 'up_good'. Down while it answers our test clients abroad
    is stored with ELSEWHERE_TEXT, so the not-working clock doesn't run (it stays)."""
    st, codes = status_rule(t, pst)
    return {"up_broken": "up_bad", "up_new": "up_good"}.get(st, st), [_bad_text(c, t) for c in codes]


def _nt_bad_lbl(bad):
    # a dead IP family on its own is Up/Broken (same rule as the page); anything else is Up/Bad
    try:
        b = [str(x).lower() for x in (bad or [])]
        if b and all("separate servers" in x or "published address" in x or (("ipv4" in x or "ipv6" in x) and ("peer" not in x or "side doesn't share peers" in x)) for x in b):
            return "Up/Broken"
    except Exception:
        pass
    return "Up/Bad"


_NT_LBL = {"up_junk": "Up/Junk", "up_slow": "Up/Slow", "up_unreliable": "Up/Unreliable"}


def _nt_why(st, t):
    sc = round(float(t.uptime or 0))
    if st == "up_slow":
        _ms = _nt_region_avg(t.url) or t.latency or 0
        return f"averages {_ms} ms across regions" if _ms >= 290 else f"reliable, but {_ms} ms latency pulls its score to {sc}, under 90"
    if st == "up_junk":
        return f"score {sc}, under 50"
    return f"score {sc}, under 90"


def _nt_quiet(t):
    """Junk trackers (score under 50) flap all day; don't log their down/up churn to the feed."""
    try:
        return round(float(t.uptime or 0)) < 50
    except Exception:
        return False


# ---- second opinion before blaming a tracker: our DNS or our network path may be the problem ----
_NT_SKIPS: dict = _url_store("_NT_SKIPS")
_NT_SIGNAL_FILE = "data/local_faults.json"


def _nt_signal(kind, host):
    try:
        d = _jload(_NT_SIGNAL_FILE)
        d = d if isinstance(d, list) else []
        d.append({"t": int(time()), "kind": kind, "host": host})
        _jsave(d[-200:], _NT_SIGNAL_FILE)
    except Exception:
        pass


_NT_DEL_REASON: dict = {}  # url -> why the check removing it is removing it, until its event and record are written
_NT_DEL_KIND: dict = {}  # url -> which rule it was: closed, upbad, not_working, junk, dead, unreliable, dns


def _nt_removal_why(url, reason, kind):
    """The check that removes a tracker says why (the words on its page, its event and /bans) and which rule it was (data:
    ingest._keep_upbad_clock goes by it, not by the words)."""
    if len(_NT_DEL_REASON) > 200:
        _NT_DEL_REASON.clear()
        _NT_DEL_KIND.clear()
    _NT_DEL_REASON[url], _NT_DEL_KIND[url] = reason, kind


def _removal_kind(rec):
    """Which rule removed it (see _NT_DEL_KIND). Records from before 2026-10-13 don't say: then their reason does, and of
    those only an Up/Bad removal ever needed telling apart (its words always said "(Up/Bad)")."""
    if rec.get("kind"):
        return rec["kind"]
    return "upbad" if "(Up/Bad)" in str(rec.get("reason") or "") else None


def _nt_dns_skip(r, i):
    while True:
        n = r[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:
            return i + 2
        i += 1 + n


def _nt_public_ips(host):
    """Addresses 1.1.1.1 and 9.9.9.9 give for host (A and AAAA). None if neither resolver answered at all."""
    import socket as _s, struct as _st, random as _r, ipaddress as _ipa
    try:
        q = b"".join(bytes([len(x)]) + x.encode() for x in host.strip(".").split(".")) + b"\0"
    except Exception:
        return None
    out, answered = set(), False
    for srv in ("1.1.1.1", "9.9.9.9"):
        for qt in (1, 28):
            tid = _r.getrandbits(16)
            pkt = _st.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0) + q + _st.pack(">HH", qt, 1)
            sk = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
            sk.settimeout(3)
            try:
                sk.sendto(pkt, (srv, 53))
                r = sk.recv(4096)
                rid, fl, qd, an = _st.unpack(">HHHH", r[:8])
                if rid != tid or not fl & 0x8000:
                    continue
                answered = True
                i = 12
                for _ in range(qd):
                    i = _nt_dns_skip(r, i) + 4
                for _ in range(an):
                    i = _nt_dns_skip(r, i)
                    typ, _c, _t, rdl = _st.unpack(">HHIH", r[i:i + 10])
                    i += 10
                    if (typ, rdl) in ((1, 4), (28, 16)):
                        out.add(str(_ipa.ip_address(r[i:i + rdl])))
                    i += rdl
            except Exception:
                pass
            finally:
                sk.close()
    return out if answered else None


def _nt_ip_public(x):
    return scraper.ip_is_public(x)


def _nt_public_dns_has(host):
    """Ask 1.1.1.1 / 9.9.9.9 directly (bypassing the local resolver) whether the name exists (A or AAAA)."""
    import socket as _s, struct as _st, random as _r
    try:
        q = b"".join(bytes([len(p)]) + p.encode() for p in host.strip(".").split(".")) + b"\0"
    except Exception:
        return False
    for srv in ("1.1.1.1", "9.9.9.9"):
        for qt in (1, 28):
            tid = _r.getrandbits(16)
            pkt = _st.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0) + q + _st.pack(">HH", qt, 1)
            s = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
            s.settimeout(3)
            try:
                s.sendto(pkt, (srv, 53))
                r = s.recv(1500)
                if len(r) >= 12:
                    rid, fl, _qd, an = _st.unpack(">HHHH", r[:8])
                    if rid == tid and (fl & 0xF) == 0 and an > 0:
                        return True
            except OSError:
                pass
            finally:
                s.close()
    return False


def _nt_reachable_elsewhere(url):
    """Does the tracker work for our test clients abroad: a genuine announce answer (not its own error message, not an
    error page) through any VPN exit, on any IP family it has? (Before 2026-10-12: a connection reply or anything
    bencoded, over IPv4 only.)"""
    try:
        return scraper.announce_via_exits(url) is not None
    except Exception:
        return False


def _nt_local_fault(t, err):
    """True = the failure is ours (DNS lying, or our path broken while VPN exits reach the tracker): skip, don't record.
    Capped at 6 skips in a row (~30 min) so a tracker that has banned this server still gets recorded eventually."""
    host = (getattr(t, "host", "") or "").lower()
    msg = str(err).lower()
    if _NT_SKIPS.get(t.url, 0) >= 6:
        _NT_SKIPS.pop(t.url, None)
        return False
    kind = None
    if "resolve" in msg and host and _nt_public_dns_has(host):
        kind = "dns"
    # no proper answer here, but a genuine one for our test clients abroad: it works for its users, so it stays (Down from
    # NZ), whatever failed here: a timeout, a refusal, a CDN's 403, its own "you're banned". Not DNS (its own check above),
    # nor a check that's removing it anyway. The answer abroad must be a real announce answer, so a tracker refusing
    # everyone with its own message (a whitelist) isn't counted, and its CLOSED rule judges it as before.
    elif _nt_down_label(msg) != "DNS" and not getattr(t, "to_be_deleted", False) and not _nt_vps_retry_ok(t.url) \
            and _nt_reachable_elsewhere(t.url):
        # "path" (no answer, or refused) is what nt-watch counts as a sign of trouble on our own network; a reply that
        # says no (an HTTP error, its own message) is about this server, not the network
        kind = "path" if _nt_down_label(msg) in ("Timeout", "Refused") else "blocked"
    if not kind:
        _NT_SKIPS.pop(t.url, None)
        return False
    _nt_signal(kind, host)
    if kind in ("path", "blocked"):  # down from Wellington, up elsewhere: record it as half an outage instead of skipping
        t._nt_partial = True
        logger.warning("%s PARTIAL: '%s' from Wellington but answers via VPN exits - recorded as half down", t.url, err)
        return False
    _NT_SKIPS[t.url] = _NT_SKIPS.get(t.url, 0) + 1
    logger.warning("%s LOCAL FAULT (%s): '%s' here, but it works from elsewhere - not counted", t.url, kind, err)
    return True


def _nt_is_new(t, sc=None, ms=None):
    """Still in probation (under 7 days of history, score held under the age ceiling) and reliable on its own record:
    healthy, just new. Judged on the uncapped availability x stability, so the ceiling alone can never make a new tracker
    look unreliable; real misses still can. (sc and ms are unused, kept for the callers.)"""
    age = (time() - int(getattr(t, "added", 0) or 0)) / 86400.0
    h = list(getattr(t, "historic", None) or [])
    if age >= 7 or len(h) >= 336:
        return False
    availability, stability = _nt_avail_stab(h)
    return availability * stability * 100.0 >= 90.0


def _nt_vps_retry_ok(url):
    """Re-try from this server first: if it gives a genuine answer now, the failure was a blip, not our network path."""
    try:
        return scraper.answers_here(url)
    except Exception:
        return False


# ---- display order: up trackers by score then latency; down trackers last, least time down first ----
_nt_ae_orig = _attach_extras


def _attach_extras(trackers):
    r = _nt_ae_orig(trackers)
    try:
        _now = time()
        trackers.sort(key=lambda t: (0, -round(float(t.uptime or 0)), t.latency or 99999) if t.status == 1 else (1, _now - int(t.last_uptime or 0), 0))
    except Exception:
        pass
    return r


# ---- a tracker's own records follow the tracker, not its URL: when a better protocol replaces it (UDP for HTTP),
# everything stored under the old URL moves to the new one (every store in _STORES) ----

_REINSTATED_FILE = "data/reinstated.json"
REINSTATED: dict = _url_store("REINSTATED", _REINSTATED_FILE)  # url -> when it was reinstated at its operator's request (kept 3 days)


def _reinstated_mark(url, now=None):
    now = int(now or time())
    for u in [u for u, t in REINSTATED.items() if now - int(t) >= 3 * 86400]:
        REINSTATED.pop(u)
    REINSTATED[url] = now
    _jsave(REINSTATED, _REINSTATED_FILE)


def _store_drop(url, flag):
    """Drop a tracker's records from every store marked `flag` ("peer" or "protocol"), saving the files that changed."""
    g = globals()
    for n, s in _STORES.items():
        if s[flag] and g[n].pop(url, None) is not None and s["file"]:
            _jsave(g[n], s["file"])
    _probe_save()


def _peer_reset(url):
    """Forget a tracker's peer-test results (a reinstated tracker is judged on tests after its fix, not the failures
    that got it removed; its carried Up/Bad clock still removes it after 3 new failures if it isn't fixed)."""
    _store_drop(url, "peer")


def _protocol_reset(url):
    """After a better protocol replaced a tracker (UDP for HTTP): its history, latency and clocks carry over, but what
    depends on the protocol starts afresh, so the old protocol's failed peer tests or dead address can't remove the new
    one at its first check. A clock that's still running removes it soon if the new protocol has the same fault."""
    _peer_reset(url)
    _store_drop(url, "protocol")


def _nt_migrate_url(old, new):
    """Move everything stored under the old URL to the new one (latency history, daily summary, peer/address/fake-peer
    history, state and its clocks, interval, warnings...). Returns the stores that had something."""
    if not old or not new or old == new:
        return []
    g = globals()
    moved = []
    for name, s in _STORES.items():
        d = g[name]
        if old not in d:
            continue
        v = d.pop(old)
        if name == "DAILY" and new in d:  # keep both, one row per day (the new URL's rows win a clash)
            days = {r[0]: r for r in v}
            days.update({r[0]: r for r in d[new]})
            v = [days[k] for k in sorted(days)]
        d[new] = v
        if s["file"]:
            _jsave(d, s["file"])
        moved.append(name)
    _probe_save()
    logger.info("Moved %s's records to %s: %s", old, new, ", ".join(moved) or "nothing")
    return moved
