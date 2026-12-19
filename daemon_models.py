"""
Pydantic v2 models for Hydra Torrent Daemon REST API.
No imports from other hydra modules - keeps this file importable in any context.
"""

from enum import Enum
from typing import Any, List, Literal, Optional, Dict
from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class TransferStatus(str, Enum):
    Queued = "Queued"
    Checking = "Checking"
    Downloading = "Downloading"
    Seeding = "Seeding"
    Paused = "Paused"
    Failed = "Failed"
    Complete = "Complete"


# ---------------------------------------------------------------------------
# Transfer models
# ---------------------------------------------------------------------------

class TransferState(BaseModel):
    """Full snapshot of a single torrent's state."""
    name: str
    magnet: Optional[str] = None
    size: int = 0                   # bytes
    bytes_done: int = 0             # bytes downloaded
    progress: float = 0.0          # 0-100
    speed_down: float = 0.0        # bytes/sec
    speed_up: float = 0.0          # bytes/sec
    eta: str = "N/A"
    peers: int = 0
    seeds: int = 0
    pieces: List[bool] = []        # libtorrent bitfield, may be large
    num_pieces: int = 0
    status: str = "Queued"
    paused: bool = False
    vpn_paused: bool = False
    moved_to_plex: bool = False
    plex_path: Optional[str] = None
    error: Optional[str] = None
    start_time: float = 0.0
    completed_at: Optional[float] = None   # 0: long ago, unknown when
    ratio: float = 0.0            # upload / download size (all-time, survives restarts)
    total_uploaded: int = 0       # cumulative bytes uploaded (all sessions)
    stuck: Optional[int] = None   # files nobody has, while a download can't finish
    skipped_files: List[int] = [] # file indexes it finished without
    tracker_host: Optional[str] = None   # the Transfers filter searches it too


class AddMagnetRequest(BaseModel):
    magnet: str
    save_path: Optional[str] = None  # override download directory


class AddTorrentUrlRequest(BaseModel):
    url: str
    save_path: Optional[str] = None


class PreviewTorrentRequest(BaseModel):
    """Either magnet or url must be set; the other left as None."""
    magnet: Optional[str] = None
    url: Optional[str] = None
    save_path: Optional[str] = None


class CommitPreviewRequest(BaseModel):
    save_path: Optional[str] = None
    # None = use the global "auto_move_to_plex" setting (default). True/False
    # explicitly overrides it for this one transfer - lets a user pick a
    # custom Save At folder and actually have it stick, instead of the
    # video file getting auto-organized into Plex/Jellyfin out from under
    # them regardless of where they told it to go.
    auto_organize: Optional[bool] = None


class SearchRequest(BaseModel):
    query: str
    mode: str = "jackett"            # "jackett" | "local"
    server: Optional[str] = None   # required when mode="local"


class SearchResult(BaseModel):
    name: str
    size: int = 0
    seeders: int = 0
    leechers: int = 0
    engine: str = ""
    engine_url: str = ""
    magnet: Optional[str] = None
    torrent_url: Optional[str] = None
    published: Optional[str] = None


# ---------------------------------------------------------------------------
# Status models
# ---------------------------------------------------------------------------

class VPNStatus(BaseModel):
    connected: bool
    iface: Optional[str] = None
    vpn_ip: Optional[str] = None
    public_ip: Optional[str] = None  # fetched lazily; may be None
    country_code: Optional[str] = None  # ISO 2-letter, GeoIP on public_ip; None if not resolved yet
    # Kill switch on: with no VPN, transfers are held, not running on the real
    # connection. Lets the UI say "VPN down, paused" instead of "EXPOSED".
    kill_switch: bool = False


class DaemonStatus(BaseModel):
    running: bool
    vpn: VPNStatus
    total_download_rate: float = 0.0   # bytes/sec
    total_upload_rate: float = 0.0     # bytes/sec
    num_torrents: int = 0
    # The Seeding tab: {'on', 'choice' (None = never chosen), 'reason' it came
    # on by itself: 'import', 'private', 'rules', 'size' or ''}
    seeding_tab: Dict[str, Any] = {}
    seeding_count: int = 0             # torrents in the Seeding tab


class IntegrationHealth(BaseModel):
    """Reachability of one optional integration (Jackett/Prowlarr, Plex, or Jellyfin)."""
    configured: bool           # False = no URL/key set - not an error, just unused
    reachable: bool
    error: Optional[str] = None
    kind: Optional[str] = None  # indexer only: "jackett" or "prowlarr"


class HealthStatus(BaseModel):
    """Full picture of everything that can silently break without a user noticing."""
    vpn: VPNStatus
    jackett: IntegrationHealth
    plex: IntegrationHealth
    jellyfin: IntegrationHealth


class UpdateStatus(BaseModel):
    """Phase 1 update check: tells you, never installs anything."""
    update_available: bool
    current_version: str
    latest_version: Optional[str] = None
    release_url: Optional[str] = None
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Config models
# ---------------------------------------------------------------------------

class ConfigResponse(BaseModel):
    plex_url: str = ""
    plex_token: str = ""
    jellyfin_url: str = ""
    jellyfin_api_key: str = ""
    jackett_api_key: str = ""
    indexing_server: str = ""
    download_dir_incomplete: str = ""
    media_dir_movies: str = ""
    media_dir_tv: str = ""
    download_dir_other: str = ""
    auto_move_to_plex: bool = True
    vpn_required: bool = False
    seed_ratio: float = 0.0           # 0 = seed forever; >0 = auto-remove at ratio
    # Tracker host -> minimum seeding hours before the seed ratio may remove a
    # torrent from it. Private torrents from a tracker not listed are never
    # removed automatically.
    tracker_rules: Dict[str, float] = {}
    download_rate_limit: int = 0      # bytes/sec; 0 = unlimited
    upload_rate_limit: int = 0        # bytes/sec; 0 = unlimited
    peer_port: int = 0                # BitTorrent listening port; 0 = default (6001)
    peer_port_fixed: bool = False     # set by the container (HYDRA_PEER_PORT); not editable
    seeding_tab: bool = False         # finished torrents move to the Seeding tab (now)
    seeding_tab_choice: Optional[bool] = None   # the user's choice; None = never chosen (off)
    daemon_api_key: str = ""          # read-only; displayed for tray config copy
    platform: str = ""                # read-only; host OS string for bug reports
    ui_password_source: str = ""      # read-only; "env", "config" or "" (no web UI password)


class ConfigUpdate(BaseModel):
    plex_url: Optional[str] = None
    plex_token: Optional[str] = None
    jellyfin_url: Optional[str] = None
    jellyfin_api_key: Optional[str] = None
    jackett_api_key: Optional[str] = None
    indexing_server: Optional[str] = None
    download_dir_incomplete: Optional[str] = None
    media_dir_movies: Optional[str] = None
    media_dir_tv: Optional[str] = None
    download_dir_other: Optional[str] = None
    auto_move_to_plex: Optional[bool] = None
    vpn_required: Optional[bool] = None
    seed_ratio: Optional[float] = None
    tracker_rules: Optional[Dict[str, float]] = None
    download_rate_limit: Optional[int] = None   # bytes/sec; 0 = unlimited
    upload_rate_limit: Optional[int] = None     # bytes/sec; 0 = unlimited
    # BitTorrent listening port; 0 = default. For a VPN that forwards a port
    # to you (PIA, ProtonVPN, AirVPN), which picks the number itself.
    peer_port: Optional[int] = Field(default=None, ge=0, le=65535)
    seeding_tab: Optional[bool] = None


# ---------------------------------------------------------------------------
# File priority models
# ---------------------------------------------------------------------------

class TorrentFile(BaseModel):
    """Info about a single file inside a torrent."""
    index: int
    path: str
    size: int
    priority: int   # 0 = skip, 1 = normal, 7 = high


class FilePriorityItem(BaseModel):
    index: int
    priority: int   # 0 = skip, 1 = normal, 7 = high


class SetFilePrioritiesRequest(BaseModel):
    files: List[FilePriorityItem]


class PeerInfo(BaseModel):
    """A single peer we're currently exchanging data with on one transfer."""
    ip: str
    port: int
    country: str            # full country name, "Unknown" if GeoIP lookup failed
    country_code: str       # ISO 2-letter code, "" if unknown
    client: str              # decoded client string, e.g. "qBittorrent/4.5.2"
    connection_type: str     # "BT", "Web Seed", or "HTTP Seed"
    down_speed: float        # bytes/sec, current
    up_speed: float          # bytes/sec, current
    total_downloaded: int    # bytes, this session
    total_uploaded: int      # bytes, this session
    progress: float          # 0-100, how much of the torrent this peer has
    is_hydra: bool            # true if this peer is also running Hydra
    connecting: bool = False  # handshake not finished yet: nothing is known about this peer


# ---------------------------------------------------------------------------
# RSS Auto-Download models
# ---------------------------------------------------------------------------

class RssRule(BaseModel):
    id: str
    name: str
    query: str
    quality: str
    season: Optional[int] = None      # None = any season; 1, 2, … = specific season
    episode_mode: str = "pack"        # "pack" | "episodes" | "any"
    start_episode: Optional[int] = None  # Only add episodes >= this number
    enabled: bool = True
    created: float
    last_checked: float = 0.0
    matched_count: int = 0
    matched_titles: List[str] = []
    pending_adds: int = 0             # matches found by the last check that are still being added


class AddRssRuleRequest(BaseModel):
    name: str
    quality: str = "1080p"
    query: Optional[str] = None
    season: Optional[int] = None      # None = any season
    episode_mode: str = "pack"        # "pack" | "episodes" | "any"
    start_episode: Optional[int] = None  # Only add episodes >= this number (episodes mode only)


class PatchRssRuleRequest(BaseModel):
    enabled: Optional[bool] = None
    quality: Optional[str] = None


class SeedingMatch(BaseModel):
    """Every Seeding-tab torrent matching this, as the tab shows them:
    tracker (omitted = all trackers, '' = unknown), filter, q (name search)."""
    tracker: Optional[str] = None
    filter: str = 'all'
    q: str = ''


class SeedingBulkRequest(BaseModel):
    """Pause, resume, recheck or remove many seeding torrents at once (the
    Seeding tab's selection). Either names, or match ("select all matching";
    the match is re-evaluated when the action runs) minus exclude. remove
    keeps the files."""
    names: List[str] = Field(default=[], max_length=2000)
    match: Optional[SeedingMatch] = None
    exclude: List[str] = Field(default=[], max_length=2000)
    action: str


class TransfersBulkRequest(BaseModel):
    """Remove, pause or resume the ticked transfers. Always exact names, never
    a search: what gets removed is what the page showed as ticked. The page
    sends long lists in parts, so it can show progress and be stopped."""
    names: List[str] = Field(min_length=1, max_length=500)
    action: str
    delete_files: bool = False


class QbitImportRequest(BaseModel):
    """A qBittorrent BT_backup folder, and path mappings [[from, to], ...] for
    a qBittorrent that saw its files under other paths (Docker, another PC)."""
    path: str
    remap: List[List[str]] = Field(default=[], max_length=50)
    check_files: bool = True
    # Import everything paused, to look it over before anything announces to
    # a tracker (e.g. a private tracker whose rules don't list Hydra yet).
    start_paused: bool = False


class IndexerChoice(BaseModel):
    """Which indexer found on this computer to use (see indexer_finder)."""
    kind: Literal['jackett', 'prowlarr']


class PlexChoice(BaseModel):
    """Which of the signed-in account's Plex servers to use."""
    server_id: str
