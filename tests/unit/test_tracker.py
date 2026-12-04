"""Comprehensive tests for the Tracker class in newtrackon.tracker module."""

import re
import socket
from collections import deque
from time import time
from unittest.mock import MagicMock, patch

import pytest
from freezegun import freeze_time

from newtrackon import tracker as T
from newtrackon.persistence import HistoryData
from newtrackon.scraper import ScraperResult
from newtrackon.tracker import IP_HISTORY_WINDOW, Tracker, max_downtime


class TestTrackerInit:
    """Tests for Tracker.__init__ method."""

    def test_init_with_all_fields(self) -> None:
        """Test that __init__ correctly assigns all fields."""
        tracker = Tracker(
            url="udp://tracker.example.com:6969/announce",
            host="tracker.example.com",
            ips=["93.184.216.34"],
            latency=50,
            last_checked=1700000000,
            interval=1800,
            status=1,
            uptime=95,
            countries=["United States"],
            country_codes=["us"],
            networks=["Example ISP"],
            historic=deque([1] * 100, maxlen=1000),
            added=1704067200,
            last_downtime=1699990000,
            last_uptime=1700000000,
        )

        assert tracker.url == "udp://tracker.example.com:6969/announce"
        assert tracker.host == "tracker.example.com"
        assert tracker.ips == ["93.184.216.34"]
        assert tracker.latency == 50
        assert tracker.last_checked == 1700000000
        assert tracker.interval == 1800
        assert tracker.status == 1
        assert tracker.uptime == 95
        assert tracker.countries == ["United States"]
        assert tracker.country_codes == ["us"]
        assert tracker.networks == ["Example ISP"]
        assert len(tracker.historic) == 100
        assert tracker.added == 1704067200
        assert tracker.last_downtime == 1699990000
        assert tracker.last_uptime == 1700000000
        assert tracker.to_be_deleted is False

    def test_init_with_none_values(self) -> None:
        """Test that __init__ handles None values for optional fields."""
        tracker = Tracker(
            url="udp://tracker.example.com:6969/announce",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )

        assert tracker.url == "udp://tracker.example.com:6969/announce"
        assert tracker.host == "tracker.example.com"
        assert tracker.ips is None
        assert tracker.to_be_deleted is False


class TestValidateUrl:
    """Tests for Tracker.validate_url method."""

    @pytest.mark.usefixtures("mock_network")
    def test_validate_url_udp_scheme(self) -> None:
        """Test that UDP scheme is accepted."""
        tracker = Tracker(
            url="udp://tracker.example.com:6969",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )
        tracker.validate_url()
        assert tracker.url == "udp://tracker.example.com:6969/announce"

    @pytest.mark.usefixtures("mock_network")
    def test_validate_url_http_scheme(self) -> None:
        """Test that HTTP scheme is accepted."""
        tracker = Tracker(
            url="http://tracker.example.com:80",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )
        tracker.validate_url()
        assert tracker.url == "http://tracker.example.com:80/announce"

    @pytest.mark.usefixtures("mock_network")
    def test_validate_url_https_scheme(self) -> None:
        """Test that HTTPS scheme is accepted."""
        tracker = Tracker(
            url="https://tracker.example.com:443",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )
        tracker.validate_url()
        assert tracker.url == "https://tracker.example.com:443/announce"

    @pytest.mark.usefixtures("mock_network")
    def test_validate_url_invalid_scheme_ws(self) -> None:
        """Test that WebSocket scheme is rejected."""
        tracker = Tracker(
            url="ws://tracker.example.com:6969",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )
        with pytest.raises(RuntimeError, match="Tracker URLs have to start with"):
            tracker.validate_url()

    @pytest.mark.usefixtures("mock_network")
    def test_validate_url_invalid_scheme_ftp(self) -> None:
        """Test that FTP scheme is rejected."""
        tracker = Tracker(
            url="ftp://tracker.example.com:21",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )
        with pytest.raises(RuntimeError, match="Tracker URLs have to start with"):
            tracker.validate_url()

    @pytest.mark.usefixtures("mock_network")
    def test_validate_url_adds_announce_path(self) -> None:
        """Test that /announce path is added to URL."""
        tracker = Tracker(
            url="udp://tracker.example.com:6969/something/else",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )
        tracker.validate_url()
        assert tracker.url == "udp://tracker.example.com:6969/announce"

    @pytest.mark.usefixtures("mock_network")
    def test_validate_url_replaces_existing_path(self) -> None:
        """Test that existing path is replaced with /announce."""
        tracker = Tracker(
            url="http://tracker.example.com:80/custom/path",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )
        tracker.validate_url()
        assert "/announce" in tracker.url

    @pytest.mark.usefixtures("mock_network")
    def test_validate_url_invalid_characters_in_netloc(self) -> None:
        """Test that invalid characters in netloc are rejected."""
        tracker = Tracker(
            url="udp://tracker<script>.example.com:6969",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )
        with pytest.raises(RuntimeError, match="Invalid announce URL"):
            tracker.validate_url()

    @pytest.mark.usefixtures("mock_network")
    def test_validate_url_with_spaces(self) -> None:
        """Test that spaces in URL are rejected."""
        tracker = Tracker(
            url="udp://tracker example.com:6969",
            host="tracker.example.com",
            ips=None,
            latency=None,
            last_checked=0,
            interval=10800,
            status=0,
            uptime=0.0,
            countries=None,
            country_codes=None,
            networks=None,
            historic=deque(maxlen=1000),
            added=1704067200,
            last_downtime=0,
            last_uptime=0,
        )
        with pytest.raises(RuntimeError, match="Invalid announce URL"):
            tracker.validate_url()


class TestFromUrl:
    """Tests for Tracker.from_url class method."""

    def test_from_url_creates_tracker(self, mock_network: dict[str, MagicMock]) -> None:
        """Test that from_url creates a Tracker with correct initial values."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969)),
        ]

        tracker = Tracker.from_url("udp://tracker.example.com:6969")

        assert tracker.url == "udp://tracker.example.com:6969/announce"
        assert tracker.host == "tracker.example.com"
        assert tracker.ips == ["93.184.216.34"]
        assert isinstance(tracker.historic, deque)
        assert tracker.historic.maxlen == 1440  # 30 days of 30-minute slots
        assert tracker.added is not None

    def test_from_url_resolves_ipv4(self, mock_network: dict[str, MagicMock]) -> None:
        """Test that from_url resolves IPv4 addresses."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("1.2.3.4", 6969)),
        ]

        tracker = Tracker.from_url("udp://tracker.example.com:6969")

        assert tracker.ips is not None
        assert "1.2.3.4" in tracker.ips

    def test_from_url_resolves_ipv6(self, mock_network: dict[str, MagicMock]) -> None:
        """Test that from_url resolves IPv6 addresses."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET6, socket.SOCK_DGRAM, 17, "", ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", 6969, 0, 0)),
        ]

        tracker = Tracker.from_url("udp://tracker.example.com:6969")

        assert tracker.ips is not None
        assert "2606:2800:21f:cb07:6820:80da:af6b:8b2c" in tracker.ips

    def test_from_url_orders_ipv6_first(self, mock_network: dict[str, MagicMock]) -> None:
        """Test that from_url orders IPv6 addresses before IPv4."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("1.2.3.4", 6969)),
            (socket.AF_INET6, socket.SOCK_DGRAM, 17, "", ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", 6969, 0, 0)),
        ]

        tracker = Tracker.from_url("udp://tracker.example.com:6969")

        assert tracker.ips is not None
        assert tracker.ips[0] == "2606:2800:21f:cb07:6820:80da:af6b:8b2c"
        assert tracker.ips[1] == "1.2.3.4"

    @pytest.mark.usefixtures("mock_network")
    def test_from_url_invalid_scheme_raises(self) -> None:
        """Test that from_url raises RuntimeError for invalid scheme."""
        with pytest.raises(RuntimeError, match="Tracker URLs have to start with"):
            _ = Tracker.from_url("ftp://tracker.example.com:21")

    def test_from_url_dns_failure_raises(self, mock_network: dict[str, MagicMock]) -> None:
        """Test that from_url raises RuntimeError when DNS resolution fails."""
        mock_network["getaddrinfo"].side_effect = OSError("Name resolution failed")

        with pytest.raises(RuntimeError, match="Can't resolve IP"):
            _ = Tracker.from_url("udp://nonexistent.tracker.com:6969")

    def test_from_url_sets_added_timestamp(self, mock_network: dict[str, MagicMock]) -> None:
        """Test that from_url sets the added timestamp."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("1.2.3.4", 6969)),
        ]

        before = int(time())
        tracker = Tracker.from_url("udp://tracker.example.com:6969")
        after = int(time())

        assert isinstance(tracker.added, int)
        assert before <= tracker.added <= after


class TestRecordSlots:
    """NZ history is one entry per 30-min slot, not per check, so check frequency doesn't skew the score."""

    NOW = "2026-01-01 00:10:00"

    def _prep(self, t: Tracker, slots_ago: float) -> None:
        t.historic = deque([1] * 5, maxlen=1000)
        t._prev_checked = int(time() - slots_ago * Tracker.SLOT)

    @freeze_time(NOW)
    def test_one_slot_later_appends_one(self, sample_tracker: Tracker) -> None:
        self._prep(sample_tracker, 1)
        sample_tracker._record(1)
        assert list(sample_tracker.historic) == [1] * 6

    @freeze_time(NOW)
    def test_same_slot_keeps_the_worse_result(self, sample_tracker: Tracker) -> None:
        self._prep(sample_tracker, 0.01)
        sample_tracker._record(0)
        assert list(sample_tracker.historic) == [1] * 4 + [0]

    @freeze_time(NOW)
    def test_long_gap_is_capped(self, sample_tracker: Tracker) -> None:
        self._prep(sample_tracker, 100)
        sample_tracker._record(1)
        assert len(sample_tracker.historic) == 5 + Tracker.ADAPT_MAX // Tracker.SLOT + 1

    @freeze_time(NOW)
    def test_gap_is_split_when_status_changes(self, sample_tracker: Tracker) -> None:
        """Unknown slots between an up and a down check are shared: half old status, half new."""
        self._prep(sample_tracker, 5)
        sample_tracker._record(0)
        assert list(sample_tracker.historic)[5:] == [1, 1, 0, 0, 0]


class TestUpdateUptime:
    """Tests for Tracker.update_uptime (NZ score).

    score = recency-weighted availability * (1 - flip rate)^2 * 100, half-life 336 slots,
    capped at 80 + 20 * min(1, slots / 336) so new trackers earn a top score over 7 days.
    """

    def test_update_uptime_all_up(self, sample_tracker: Tracker) -> None:
        """All up, but only 100 slots old: held at the new-tracker ceiling."""
        sample_tracker.historic = deque([1] * 100, maxlen=1000)
        sample_tracker.update_uptime()
        assert sample_tracker.uptime == pytest.approx(80.0 + 20.0 * 100 / 336)

    def test_update_uptime_all_up_established(self, sample_tracker: Tracker) -> None:
        """All up for more than 7 days of slots: full score."""
        sample_tracker.historic = deque([1] * 400, maxlen=1000)
        sample_tracker.update_uptime()
        assert sample_tracker.uptime == pytest.approx(100.0)

    def test_update_uptime_all_down(self, sample_tracker: Tracker) -> None:
        """Test uptime calculation when all entries are down."""
        sample_tracker.historic = deque([0] * 100, maxlen=1000)
        sample_tracker.update_uptime()
        assert sample_tracker.uptime == 0.0

    def test_update_uptime_mixed(self, sample_tracker: Tracker) -> None:
        """Flapping every slot: 50% available, but stability collapses to zero."""
        sample_tracker.historic = deque([1, 0] * 50, maxlen=1000)
        sample_tracker.update_uptime()
        assert sample_tracker.uptime == 0.0

    def test_update_uptime_75_percent(self, sample_tracker: Tracker) -> None:
        """75% up but flipping every few slots: scored far below 75."""
        sample_tracker.historic = deque([1, 1, 1, 0] * 25, maxlen=1000)
        sample_tracker.update_uptime()
        assert sample_tracker.uptime == pytest.approx(19.0728, abs=1e-3)

    def test_update_uptime_one_outage_small_penalty(self, sample_tracker: Tracker) -> None:
        """One 3-hour outage in an established record costs only a little."""
        sample_tracker.historic = deque([1] * 200 + [0] * 6 + [1] * 194, maxlen=1000)
        sample_tracker.update_uptime()
        assert 97.0 < sample_tracker.uptime < 98.0

    def test_update_uptime_single_entry_up(self, sample_tracker: Tracker) -> None:
        """A single up slot: held at the new-tracker ceiling."""
        sample_tracker.historic = deque([1], maxlen=1000)
        sample_tracker.update_uptime()
        assert sample_tracker.uptime == pytest.approx(80.0 + 20.0 / 336)

    def test_update_uptime_single_entry_down(self, sample_tracker: Tracker) -> None:
        """Test uptime calculation with single down entry."""
        sample_tracker.historic = deque([0], maxlen=1000)
        sample_tracker.update_uptime()
        assert sample_tracker.uptime == 0.0


class TestIsUpIsDown:
    """Tests for Tracker.is_up and is_down methods."""

    def test_is_up_sets_status(self, sample_tracker: Tracker) -> None:
        """Test that is_up sets status to 1."""
        sample_tracker.status = 0
        sample_tracker.is_up()
        assert sample_tracker.status == 1

    def test_is_up_sets_last_uptime(self, sample_tracker: Tracker) -> None:
        """Test that is_up sets last_uptime to current time."""
        before = int(time())
        sample_tracker.is_up()
        after = int(time())
        assert before <= sample_tracker.last_uptime <= after

    def test_is_up_appends_to_historic(self, sample_tracker: Tracker) -> None:
        """Test that is_up appends 1 to historic."""
        initial_len = len(sample_tracker.historic)
        sample_tracker.is_up()
        assert len(sample_tracker.historic) == initial_len + 1
        assert sample_tracker.historic[-1] == 1

    def test_is_down_sets_status(self, sample_tracker: Tracker) -> None:
        """Test that is_down sets status to 0."""
        sample_tracker.status = 1
        sample_tracker.is_down()
        assert sample_tracker.status == 0

    def test_is_down_sets_last_downtime(self, sample_tracker: Tracker) -> None:
        """Test that is_down sets last_downtime to current time."""
        before = int(time())
        sample_tracker.is_down()
        after = int(time())
        assert before <= sample_tracker.last_downtime <= after

    def test_is_down_appends_to_historic(self, sample_tracker: Tracker) -> None:
        """Test that is_down appends 0 to historic."""
        initial_len = len(sample_tracker.historic)
        sample_tracker.is_down()
        assert len(sample_tracker.historic) == initial_len + 1
        assert sample_tracker.historic[-1] == 0


class TestUpdateIps:
    """Tests for Tracker.update_ips method."""

    @pytest.mark.parametrize(
        "address",
        [
            "64:ff9b::c0a8:1",  # NAT64 embedding private IPv4
            "64:ff9b::a00:1",
            "64:ff9b::a9fe:a9fe",  # NAT64 embedding link-local IPv4
            "::c0a8:1",  # IPv4-compatible
            "::7f00:1",
            "64:ff9b::808:808",  # Public embedded IPv4 is intentionally blocked too
            "::808:808",
            "4000::1",  # Other reserved IPv6
            "224.0.0.1",  # IPv4 multicast
            "239.255.255.250",
            "ff02::1",  # IPv6 multicast
            "ff0e::1",
            "::ffff:224.0.0.1",  # IPv4-mapped multicast
            "fec0::1",  # Deprecated IPv6 site-local
            "feff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
            "::ffff:192.168.0.1",  # IPv4-mapped private address
            "100.64.0.1",  # Shared address space
            "64:ff9b:1::a00:1",  # Local-use NAT64
            "2002:0808:0808::1",  # 6to4
            "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
        ],
    )
    @pytest.mark.parametrize("include_public", [False, True])
    def test_update_ips_rejects_special_addresses(
        self, sample_tracker: Tracker, mock_network: dict[str, MagicMock], address: str, include_public: bool
    ) -> None:
        """One disallowed DNS answer must reject the tracker, even alongside a public answer."""
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        answers = [(family, socket.SOCK_DGRAM, 17, "", (address, 6969))]
        if include_public:
            answers.append((socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969)))
        mock_network["getaddrinfo"].return_value = answers

        with pytest.raises(RuntimeError, match="not globally routable"):
            sample_tracker.update_ips()

        assert sample_tracker.ips is None
        assert sample_tracker.to_be_deleted is True

    def test_update_ips_accepts_public_mapped_ipv4(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """IPv4-mapped public destinations remain supported despite the reserved IPv6 check."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET6, socket.SOCK_DGRAM, 17, "", ("::ffff:8.8.8.8", 6969, 0, 0)),
        ]

        sample_tracker.update_ips()

        assert sample_tracker.ips == ["::ffff:8.8.8.8"]
        assert sample_tracker.to_be_deleted is False

    def test_update_ips_resolves_ipv4(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips resolves IPv4 addresses."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969)),
        ]

        sample_tracker.update_ips()

        assert sample_tracker.ips == ["93.184.216.34"]

    def test_update_ips_resolves_ipv6(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips resolves IPv6 addresses."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET6, socket.SOCK_DGRAM, 17, "", ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", 6969, 0, 0)),
        ]

        sample_tracker.update_ips()

        assert sample_tracker.ips == ["2606:2800:21f:cb07:6820:80da:af6b:8b2c"]

    def test_update_ips_orders_ipv6_before_ipv4(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips orders IPv6 addresses before IPv4."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969)),
            (socket.AF_INET6, socket.SOCK_DGRAM, 17, "", ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", 6969, 0, 0)),
        ]

        sample_tracker.update_ips()

        assert sample_tracker.ips == ["2606:2800:21f:cb07:6820:80da:af6b:8b2c", "93.184.216.34"]

    def test_update_ips_deduplicates(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips removes duplicate IPs."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 6969)),
        ]

        sample_tracker.update_ips()

        assert sample_tracker.ips == ["93.184.216.34"]

    def test_update_ips_dns_failure_raises(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips raises RuntimeError on DNS failure."""
        mock_network["getaddrinfo"].side_effect = OSError("DNS failure")

        with pytest.raises(RuntimeError, match="Can't resolve IP"):
            sample_tracker.update_ips()

        assert sample_tracker.ips is None

    def test_update_ips_empty_result_raises(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips raises RuntimeError when no IPs returned."""
        mock_network["getaddrinfo"].return_value = []

        with pytest.raises(RuntimeError, match="Can't resolve IP"):
            sample_tracker.update_ips()

    def test_update_ips_rejects_non_global_ipv4(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips rejects private/non-global IPv4 addresses."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("192.168.1.1", 6969)),
        ]

        with pytest.raises(RuntimeError, match="not globally routable"):
            sample_tracker.update_ips()

        assert sample_tracker.ips is None
        assert sample_tracker.to_be_deleted is True

    def test_update_ips_rejects_non_global_ipv6(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips rejects non-global IPv6 addresses (documentation prefix)."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET6, socket.SOCK_DGRAM, 17, "", ("2001:db8::1", 6969, 0, 0)),
        ]

        with pytest.raises(RuntimeError, match="not globally routable"):
            sample_tracker.update_ips()

        assert sample_tracker.ips is None
        assert sample_tracker.to_be_deleted is True

    def test_update_ips_rejects_loopback(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips rejects loopback addresses."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("127.0.0.1", 6969)),
        ]

        with pytest.raises(RuntimeError, match="not globally routable"):
            sample_tracker.update_ips()

        assert sample_tracker.ips is None
        assert sample_tracker.to_be_deleted is True

    def test_update_ips_rejects_unspecified(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test that update_ips rejects unspecified address (0.0.0.0)."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("0.0.0.0", 6969)),
        ]

        with pytest.raises(RuntimeError, match="not globally routable"):
            sample_tracker.update_ips()

        assert sample_tracker.ips is None
        assert sample_tracker.to_be_deleted is True


class TestUpdateStatus:
    """Tests for Tracker.update_status method."""

    @pytest.mark.usefixtures("reset_globals")
    def test_update_status_udp_success(self, sample_tracker: Tracker) -> None:
        """Test update_status with successful UDP announce."""
        # Set last_uptime to recent time to avoid deletion check
        sample_tracker.last_uptime = int(time())

        mock_getaddrinfo_return = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969)),
        ]

        with (
            patch("newtrackon.tracker.scraper.get_bep_34", return_value=(False, None)),
            patch("newtrackon.tracker.scraper.announce_udp") as mock_announce,
            patch("newtrackon.tracker.scraper.redact_origin", return_value="mocked"),
            patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()),
            patch("newtrackon.tracker.socket.getaddrinfo", return_value=mock_getaddrinfo_return),
            patch.object(sample_tracker, "update_ipapi_data"),
        ):
            mock_announce.return_value = ({"interval": 1800, "seeds": 100, "leechers": 50, "peers": []}, "93.184.216.34")

            sample_tracker.update_status()

            assert sample_tracker.status == 1
            # NZ: interval is adaptive, not the tracker's announce interval; a clean record steps up by 30 min
            assert sample_tracker.interval == 3600
            assert sample_tracker.latency is not None

    @pytest.mark.usefixtures("reset_globals")
    def test_update_status_http_success(self, sample_tracker: Tracker) -> None:
        """Test update_status with successful HTTP announce."""
        sample_tracker.url = "http://tracker.example.com:80/announce"
        # Set last_uptime to recent time to avoid deletion check
        sample_tracker.last_uptime = int(time())

        mock_getaddrinfo_return = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 80)),
        ]

        with (
            patch("newtrackon.tracker.scraper.get_bep_34", return_value=(False, None)),
            patch("newtrackon.tracker.scraper.announce_http") as mock_announce,
            patch("newtrackon.tracker.scraper.redact_origin", return_value="mocked"),
            patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()),
            patch("newtrackon.tracker.socket.getaddrinfo", return_value=mock_getaddrinfo_return),
            patch.object(sample_tracker, "update_ipapi_data"),
        ):
            mock_announce.return_value = {"interval": 1800, "complete": 100, "incomplete": 50, "peers": []}

            sample_tracker.update_status()

            assert sample_tracker.status == 1
            # NZ: interval is adaptive, not the tracker's announce interval; a clean record steps up by 30 min
            assert sample_tracker.interval == 3600

    @pytest.mark.usefixtures("reset_globals")
    def test_update_status_announce_failure(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test update_status when announce fails."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969)),
        ]

        with (
            patch("newtrackon.tracker.scraper.get_bep_34", return_value=(False, None)),
            patch("newtrackon.tracker.scraper.announce_udp") as mock_announce,
            patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()),
            patch.object(sample_tracker, "update_ipapi_data"),
        ):
            mock_announce.side_effect = RuntimeError("UDP timeout")

            sample_tracker.update_status()

            assert sample_tracker.status == 0

    @pytest.mark.usefixtures("mock_network", "reset_globals")
    def test_update_status_marks_old_tracker_for_deletion(self, sample_tracker: Tracker) -> None:
        """Test that tracker unresponsive for too long is marked for deletion."""
        sample_tracker.last_uptime = int(time()) - max_downtime - 1

        with patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()):
            sample_tracker.update_status()

            assert sample_tracker.to_be_deleted is True
            assert sample_tracker.status == 0

    @pytest.mark.usefixtures("reset_globals")
    def test_update_status_dns_failure(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test update_status handles DNS resolution failure."""
        mock_network["getaddrinfo"].side_effect = OSError("DNS failure")

        with (
            patch("newtrackon.tracker.scraper.get_bep_34", return_value=(False, None)),
            patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()),
        ):
            sample_tracker.update_status()

            assert sample_tracker.status == 0

    @pytest.mark.parametrize("dns_error", [True, False], ids=["dns-error", "empty-answer"])
    def test_failed_dns_expires_ip_history(self, sample_tracker: Tracker, dns_error: bool) -> None:
        """Failed lookups expire history without renewing the last successful addresses."""
        now = 1800000000
        sample_tracker.last_uptime = now
        sample_tracker.recent_ips = {
            "93.184.216.34": now - IP_HISTORY_WINDOW - 1,
            "1.1.1.1": now - IP_HISTORY_WINDOW,
            "8.8.8.8": now - 60,
        }

        with (
            patch("newtrackon.tracker.time", return_value=now) as mock_time,
            patch("newtrackon.scraper.get_bep_34", return_value=(False, None)),
            patch(
                "socket.getaddrinfo",
                side_effect=socket.gaierror("DNS failure") if dns_error else None,
                return_value=[],
            ),
        ):
            sample_tracker.update_status()

            assert sample_tracker.ips is None
            assert sample_tracker.status == 0
            assert sample_tracker.to_be_deleted is False
            assert sample_tracker.recent_ips == {
                "1.1.1.1": now - IP_HISTORY_WINDOW,
                "8.8.8.8": now - 60,
            }

            mock_time.return_value = now + IP_HISTORY_WINDOW
            sample_tracker.update_status()

            assert sample_tracker.recent_ips == {}

    @pytest.mark.usefixtures("reset_globals")
    def test_update_status_sets_interval_when_uptime_zero(
        self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]
    ) -> None:
        """NZ dead ramp: a dead tracker is checked after 60 min, then +30 min per failed check (max 4 h)."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969)),
        ]

        with (
            patch("newtrackon.tracker.scraper.get_bep_34", return_value=(False, None)),
            patch("newtrackon.tracker.scraper.announce_udp") as mock_announce,
            patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()),
            patch.object(sample_tracker, "update_ipapi_data"),
        ):
            mock_announce.side_effect = RuntimeError("UDP timeout")
            sample_tracker.historic = deque([0] * 10, maxlen=1000)

            sample_tracker.update_status()

            assert sample_tracker.status == 0
            assert sample_tracker.interval == 3600

            sample_tracker.update_status()
            assert sample_tracker.interval == 5400


class TestUpdateSchemeFromBep34:
    """Tests for Tracker.update_scheme_from_bep_34 method."""

    def test_bep34_denies_connection(self, sample_tracker: Tracker) -> None:
        """Test that BEP34 denial marks tracker for deletion."""
        with patch("newtrackon.tracker.scraper.get_bep_34", return_value=(True, [])):
            with pytest.raises(RuntimeError, match="Host denied connection"):
                sample_tracker.update_scheme_from_bep_34()

            assert sample_tracker.to_be_deleted is True

    def test_bep34_updates_scheme_to_udp(self, sample_tracker: Tracker) -> None:
        """Test that BEP34 can update scheme to UDP."""
        sample_tracker.url = "http://tracker.example.com:80/announce"

        with patch("newtrackon.tracker.scraper.get_bep_34", return_value=(True, [("udp", 6969)])):
            sample_tracker.update_scheme_from_bep_34()

            assert sample_tracker.url.startswith("udp://")
            assert ":6969" in sample_tracker.url

    def test_bep34_tcp_probes_when_switching_from_udp(self, sample_tracker: Tracker) -> None:
        """Test that BEP34 TCP probes HTTPS/HTTP when current scheme is UDP."""
        assert sample_tracker.url == "udp://tracker.example.com:6969/announce"
        with (
            patch("newtrackon.tracker.scraper.get_bep_34", return_value=(True, [("tcp", 443)])),
            patch(
                "newtrackon.tracker.scraper.attempt_https_http",
                return_value=ScraperResult(1800, "https://tracker.example.com:443/announce", 50),
            ),
        ):
            sample_tracker.update_scheme_from_bep_34()

            assert sample_tracker.url == "https://tracker.example.com:443/announce"

    def test_bep34_tcp_probe_failure_keeps_udp_url(self, sample_tracker: Tracker) -> None:
        """Test that BEP34 TCP keeps existing URL when probe fails."""
        original_url = sample_tracker.url
        with (
            patch("newtrackon.tracker.scraper.get_bep_34", return_value=(True, [("tcp", 443)])),
            patch("newtrackon.tracker.scraper.attempt_https_http", return_value=None),
        ):
            sample_tracker.update_scheme_from_bep_34()

            assert sample_tracker.url == original_url

    def test_bep34_tcp_preserves_existing_http_scheme(self, sample_tracker: Tracker) -> None:
        """Test that BEP34 TCP preserves existing HTTP scheme and only updates port."""
        sample_tracker.url = "http://tracker.example.com:80/announce"
        with patch("newtrackon.tracker.scraper.get_bep_34", return_value=(True, [("tcp", 8080)])):
            sample_tracker.update_scheme_from_bep_34()

            assert sample_tracker.url == "http://tracker.example.com:8080/announce"

    def test_bep34_tcp_preserves_existing_https_scheme(self, sample_tracker: Tracker) -> None:
        """Test that BEP34 TCP preserves existing HTTPS scheme and only updates port."""
        sample_tracker.url = "https://tracker.example.com:443/announce"
        with patch("newtrackon.tracker.scraper.get_bep_34", return_value=(True, [("tcp", 8080)])):
            sample_tracker.update_scheme_from_bep_34()

            assert sample_tracker.url == "https://tracker.example.com:8080/announce"

    def test_bep34_no_valid_record(self, sample_tracker: Tracker) -> None:
        """Test that no BEP34 record doesn't modify URL."""
        original_url = sample_tracker.url

        with patch("newtrackon.tracker.scraper.get_bep_34", return_value=(False, None)):
            sample_tracker.update_scheme_from_bep_34()

            assert sample_tracker.url == original_url


class TestClearTracker:
    """Tests for Tracker.clear_tracker method."""

    @pytest.mark.usefixtures("reset_globals")
    def test_clear_tracker_sets_status_down(self, sample_tracker: Tracker) -> None:
        """Test that clear_tracker marks tracker as down."""
        sample_tracker.status = 1

        with patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()):
            sample_tracker.clear_tracker("Test reason")

            assert sample_tracker.status == 0

    @pytest.mark.usefixtures("reset_globals")
    def test_clear_tracker_clears_geo_data(self, sample_tracker: Tracker) -> None:
        """Test that clear_tracker clears geolocation data."""
        with patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()):
            sample_tracker.clear_tracker("Test reason")

            assert sample_tracker.countries is None
            assert sample_tracker.networks is None
            assert sample_tracker.country_codes is None

    @pytest.mark.usefixtures("reset_globals")
    def test_clear_tracker_clears_latency(self, sample_tracker: Tracker) -> None:
        """Test that clear_tracker clears latency."""
        sample_tracker.latency = 100

        with patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()):
            sample_tracker.clear_tracker("Test reason")

            assert sample_tracker.latency is None

    @pytest.mark.usefixtures("reset_globals")
    def test_clear_tracker_sets_last_checked(self, sample_tracker: Tracker) -> None:
        """Test that clear_tracker updates last_checked."""
        before = int(time())

        with patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()):
            sample_tracker.clear_tracker("Test reason")

        after = int(time())
        assert before <= sample_tracker.last_checked <= after

    @pytest.mark.usefixtures("reset_globals")
    def test_clear_tracker_appends_to_raw_data(self, sample_tracker: Tracker) -> None:
        """Test that clear_tracker appends debug info to raw_data."""
        raw_data: deque[HistoryData] = deque()

        with patch("newtrackon.tracker.persistence.raw_data", raw_data):
            sample_tracker.clear_tracker("Test reason")

            assert len(raw_data) == 1
            assert raw_data[0]["status"] == 0
            assert raw_data[0]["info"] == "Test reason"


class TestUpdateIpapiData:
    """Tests for Tracker.update_ipapi_data method."""

    def test_update_ipapi_data_single_ip(self, sample_tracker: Tracker) -> None:
        """Test that update_ipapi_data fetches data for single IP."""
        sample_tracker.ips = ["93.184.216.34"]

        with patch.object(Tracker, "ip_api", return_value="United States\nus\nExample ISP"):
            sample_tracker.update_ipapi_data()

            assert sample_tracker.countries == ["United States"]
            assert sample_tracker.country_codes == ["us"]
            assert sample_tracker.networks == ["Example ISP"]

    def test_update_ipapi_data_multiple_ips(self, sample_tracker: Tracker) -> None:
        """Test that update_ipapi_data fetches data for multiple IPs."""
        sample_tracker.ips = ["93.184.216.34", "2001:db8::1"]

        def mock_ip_api(ip: str) -> str:
            if ip == "93.184.216.34":
                return "United States\nus\nISP1"
            return "Germany\nde\nISP2"

        with patch.object(Tracker, "ip_api", side_effect=mock_ip_api):
            sample_tracker.update_ipapi_data()

            assert sample_tracker.countries == ["United States", "Germany"]
            assert sample_tracker.country_codes == ["us", "de"]
            assert sample_tracker.networks == ["ISP1", "ISP2"]

    def test_update_ipapi_data_no_ips(self, sample_tracker: Tracker) -> None:
        """Test that update_ipapi_data handles None IPs."""
        sample_tracker.ips = None

        sample_tracker.update_ipapi_data()

        assert sample_tracker.countries == []
        assert sample_tracker.country_codes == []
        assert sample_tracker.networks == []

    def test_update_ipapi_data_invalid_response(self, sample_tracker: Tracker) -> None:
        """Test that update_ipapi_data handles invalid API response."""
        sample_tracker.ips = ["93.184.216.34"]

        with patch.object(Tracker, "ip_api", return_value="Error"):
            sample_tracker.update_ipapi_data()

            # Should not add data when response is invalid (not 3 lines)
            assert sample_tracker.countries == []


class TestIpApi:
    """Tests for Tracker.ip_api static method."""

    def test_ip_api_success(self) -> None:
        """Test successful IP API query."""
        mock_response = MagicMock()
        mock_response.read = MagicMock(return_value=b"United States\nus\nExample ISP")

        with patch("urllib.request.urlopen", return_value=mock_response), patch("time.sleep"):
            result = Tracker.ip_api("93.184.216.34")

            assert result == "United States\nus\nExample ISP"

    def test_ip_api_has_a_timeout(self) -> None:
        """The request is bounded: a server that accepts and never answers must not block the check loop."""
        mock_response = MagicMock()
        mock_response.read = MagicMock(return_value=b"New Zealand\nnz\nExample ISP")

        with patch("urllib.request.urlopen", return_value=mock_response) as m, patch("time.sleep"):
            Tracker.ip_api("93.184.216.34")

        timeout = m.call_args.kwargs.get("timeout")
        assert timeout is not None and 0 < timeout <= 30

    def test_ip_api_timeout_is_error(self) -> None:
        """A timed-out query ends as "Error", like any other network failure."""
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            assert Tracker.ip_api("93.184.216.34") == "Error"

    def test_ip_api_network_error(self) -> None:
        """Test IP API query with network error."""
        with patch("urllib.request.urlopen", side_effect=OSError("Network error")):
            result = Tracker.ip_api("93.184.216.34")

            assert result == "Error"


class TestMaxDowntimeConstant:
    """Tests for max_downtime constant."""

    def test_max_downtime_value(self) -> None:
        """Test that max_downtime is approximately 1.5 years in seconds."""
        # 1.5 years = 1.5 * 365.25 * 24 * 60 * 60 = 47335380 seconds
        # The constant is 47304000, which is approximately 1.5 years
        expected_approx = 1.5 * 365 * 24 * 60 * 60
        assert abs(max_downtime - expected_approx) < 100000  # Within ~1 day tolerance


class TestEdgeCases:
    """Tests for edge cases and error handling."""

    def test_tracker_with_ip_as_hostname_in_url(self, mock_network: dict[str, MagicMock]) -> None:
        """Test tracker creation with IP address as hostname."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969)),
        ]

        # IP address as hostname should work (getaddrinfo resolves it)
        tracker = Tracker.from_url("udp://93.184.216.34:6969")

        assert tracker.host == "93.184.216.34"
        assert tracker.ips == ["93.184.216.34"]

    def test_empty_historic_deque(self, sample_tracker: Tracker) -> None:
        """NZ: update_uptime with an empty history scores 0 instead of raising ZeroDivisionError."""
        sample_tracker.historic = deque(maxlen=1000)

        sample_tracker.update_uptime()

        assert sample_tracker.uptime == 0.0

    def test_tracker_url_without_port(self, mock_network: dict[str, MagicMock]) -> None:
        """Test tracker URL without explicit port."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 80)),
        ]

        tracker = Tracker.from_url("http://tracker.example.com")

        assert tracker.url == "http://tracker.example.com/announce"

    def test_update_ips_with_multiple_address_families(self, sample_tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        """Test update_ips handles multiple address families correctly."""
        mock_network["getaddrinfo"].return_value = [
            (socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("1.2.3.4", 6969)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", 6969)),
            (socket.AF_INET6, socket.SOCK_DGRAM, 17, "", ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", 6969, 0, 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:21f:cb07:6820:80da:af6b:8b2c", 6969, 0, 0)),
        ]

        sample_tracker.update_ips()

        # Should deduplicate and order IPv6 first
        assert sample_tracker.ips == ["2606:2800:21f:cb07:6820:80da:af6b:8b2c", "1.2.3.4"]


class TestNZGuards:
    """NZ "is it our fault?" guards: a failure is only blamed on the tracker when this monitor is fine.

    The autouse nz_isolation fixture sets these guards to the upstream path; each test here overrides one.
    """

    @staticmethod
    def _failing_check(tracker: Tracker, mock_network: dict[str, MagicMock]) -> None:
        mock_network["getaddrinfo"].return_value = [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("93.184.216.34", 6969))]
        with (
            patch("newtrackon.tracker.scraper.get_bep_34", return_value=(False, None)),
            patch("newtrackon.tracker.scraper.announce_udp", side_effect=RuntimeError("UDP timeout")),
            patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()),
            patch.object(tracker, "update_ipapi_data"),
        ):
            tracker.update_status()

    @pytest.mark.usefixtures("reset_globals")
    def test_monitor_offline_records_nothing(
        self, sample_tracker: Tracker, mock_network: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Our own outage: the tracker stays up, history is untouched, and it is re-checked in about 5 minutes."""
        import newtrackon.tracker as T

        monkeypatch.setattr(T, "_monitor_online", lambda: False)
        sample_tracker.last_uptime = int(time())
        before = list(sample_tracker.historic)

        self._failing_check(sample_tracker, mock_network)

        assert sample_tracker.status == 1
        assert list(sample_tracker.historic) == before
        assert sample_tracker.to_be_deleted is False
        assert abs(sample_tracker.last_checked - (int(time()) - sample_tracker.interval + 300)) <= 2

    @pytest.mark.usefixtures("mock_network", "reset_globals")
    def test_monitor_offline_never_deletes(self, sample_tracker: Tracker, monkeypatch: pytest.MonkeyPatch) -> None:
        """A tracker past max_downtime is not deleted while this monitor is offline."""
        import newtrackon.tracker as T

        monkeypatch.setattr(T, "_monitor_online", lambda: False)
        sample_tracker.last_uptime = int(time()) - max_downtime - 1

        with patch("newtrackon.tracker.persistence.raw_data", deque[HistoryData]()):
            sample_tracker.update_status()

        assert sample_tracker.to_be_deleted is False

    @pytest.mark.usefixtures("reset_globals")
    def test_local_fault_records_nothing(
        self, sample_tracker: Tracker, mock_network: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Works from elsewhere (our DNS or path is broken): nothing is recorded against the tracker."""
        import newtrackon.tracker as T

        monkeypatch.setattr(T, "_nt_local_fault", lambda t, err: True)
        sample_tracker.last_uptime = int(time())
        before = list(sample_tracker.historic)

        self._failing_check(sample_tracker, mock_network)

        assert sample_tracker.status == 1
        assert list(sample_tracker.historic) == before

    @pytest.mark.parametrize("public_answer", [None, {"93.184.216.34"}], ids=["no-resolver-answered", "public-ip-elsewhere"])
    def test_private_ip_kept_unless_public_resolvers_agree(
        self,
        sample_tracker: Tracker,
        mock_network: dict[str, MagicMock],
        monkeypatch: pytest.MonkeyPatch,
        public_answer: set[str] | None,
    ) -> None:
        """Local DNS says private, but Cloudflare/Quad9 don't confirm it: the tracker is kept, not deleted."""
        import newtrackon.tracker as T

        monkeypatch.setattr(T, "_nt_public_ips", lambda host: public_answer)
        mock_network["getaddrinfo"].return_value = [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("127.0.0.1", 6969))]

        with pytest.raises(T._NtOurDNS, match="not a public address, but public DNS gives"):  # our fault: not counted
            sample_tracker.update_ips()

        assert sample_tracker.ips is None
        assert sample_tracker.to_be_deleted is False


class TestRemovalDenylist:
    """Removed trackers can't be resubmitted for 30 days, every time they are removed."""

    def _evict(self, t: Tracker) -> None:
        t.added = int(time()) - 30 * 86400
        t.last_uptime = int(time()) - 6 * 86400  # no answer for 6 days
        t.historic = deque([0] * 200, maxlen=1000)
        t.update_uptime()
        assert t.to_be_deleted is True

    def _lines(self) -> list[str]:
        with open("data/denylist.txt", encoding="utf-8") as f:
            return [ln for ln in f.read().splitlines() if ln.strip()]

    def test_expired_entry_gets_a_fresh_one(self, sample_tracker: Tracker) -> None:
        with open("data/denylist.txt", "w", encoding="utf-8") as f:
            f.write(f"tracker.example.com {int(time()) - 40 * 86400}\n")  # removed before, ban expired
        self._evict(sample_tracker)
        lines = self._lines()
        assert len(lines) == 2 and abs(int(lines[1].split()[1]) - int(time())) <= 2

    def test_active_ban_is_not_duplicated(self, sample_tracker: Tracker) -> None:
        with open("data/denylist.txt", "w", encoding="utf-8") as f:
            f.write(f"tracker.example.com {int(time()) - 5 * 86400}\n")
        self._evict(sample_tracker)
        assert len(self._lines()) == 1

    def test_permanent_ban_is_left_alone(self, sample_tracker: Tracker) -> None:
        with open("data/denylist.txt", "w", encoding="utf-8") as f:
            f.write("tracker.example.com\n")
        self._evict(sample_tracker)
        assert self._lines() == ["tracker.example.com"]

    def test_reason_says_which_rule(self, sample_tracker: Tracker) -> None:
        self._evict(sample_tracker)  # silent for 6 days
        assert T._NT_DEL_REASON[sample_tracker.url] == "no answer for 6 days" and T._NT_DEL_KIND[sample_tracker.url] == "dead"

    def test_reason_for_too_unreliable(self, sample_tracker: Tracker) -> None:
        t = sample_tracker
        t.added = int(time()) - 30 * 86400
        t.last_uptime = int(time()) - 3600  # answered an hour ago
        t.historic = deque(([1] + [0] * 9) * 20, maxlen=1440)  # up 1 slot in 10, flipping constantly
        t.update_uptime()
        assert t.to_be_deleted is True
        assert re.fullmatch(r"too unreliable: \d+% once dropouts are counted \(under 15%\)", T._NT_DEL_REASON[t.url])
        assert T._NT_DEL_KIND[t.url] == "unreliable"
