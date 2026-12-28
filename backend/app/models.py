"""API models — the frontend contract of SPEC §2."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

NodeType = Literal["shelly", "external", "unknown_shelly"]
EdgeStatus = Literal["ok", "disabled", "dangling", "unparsed"]


class Port(BaseModel):
    id: str
    label: str
    kind: str
    active: bool | None = None


class Node(BaseModel):
    id: str
    type: NodeType
    label: str
    model: str | None = None
    ip: str | None = None
    gen: int | None = None
    online: bool | None = None
    replaced: bool = False
    inputs: list[Port] = Field(default_factory=list)
    outputs: list[Port] = Field(default_factory=list)
    position: dict[str, float] | None = None


class Edge(BaseModel):
    id: str
    source: str
    sourcePort: str
    target: str
    targetPort: str
    command: str
    params: dict[str, Any] | None = None
    status: EdgeStatus
    rawUrl: str


class Graph(BaseModel):
    nodes: list[Node] = Field(default_factory=list)
    edges: list[Edge] = Field(default_factory=list)


class ActionUrl(BaseModel):
    id: str
    position: int
    raw_url: str


class ActionSlot(BaseModel):
    id: str
    source_kind: str
    source_idx: int
    event: str
    native_key: str
    enabled: bool
    name: str | None = None
    label: str
    urls: list[ActionUrl] = Field(default_factory=list)


class Channel(BaseModel):
    id: str
    kind: str
    idx: int
    name: str | None = None
    label: str
    # Commands the guided builder can emit for this channel, each with the
    # parameters it accepts on this device's generation (SPEC §4).
    commands: dict[str, list[str]] = Field(default_factory=dict)


class Device(BaseModel):
    id: str
    ip: str
    gen: int
    model: str
    name: str | None = None
    fw_version: str | None = None
    profile: str | None = None
    auth_required: bool = False
    online: bool = True
    first_seen: str
    last_seen: str
    # 'replaced' devices keep their history but are no longer scanned (SPEC §9.3).
    status: Literal["active", "replaced"] = "active"
    replaced_by: str | None = None
    channels: list[Channel] = Field(default_factory=list)
    slots: list[ActionSlot] = Field(default_factory=list)


class DeviceDetail(Device):
    raw_info: dict[str, Any] | None = None
    has_credentials: bool = False
    snapshot_count: int = 0
    last_snapshot_at: str | None = None


class DeviceReference(BaseModel):
    """An action on another device that calls this one (SPEC §9.1)."""

    slot_id: str
    slot_label: str
    device_id: str
    device_name: str | None = None
    enabled: bool
    raw_url: str


# --- Phase 2: the guided action builder (SPEC §4, §5.1) ----------------------


class UrlParse(BaseModel):
    """What the resolver makes of one URL, for the form and the URL list."""

    raw_url: str
    target_type: str
    status: str
    command: str
    label: str
    params: dict[str, Any] = Field(default_factory=dict)
    target_device_id: str | None = None
    target_device_name: str | None = None
    channel_id: str | None = None
    channel_label: str | None = None
    external_host: str | None = None
    external_path: str | None = None
    webhook_id: str | None = None
    summary: str


class SlotUrl(ActionUrl):
    parsed: UrlParse


class SlotDetail(BaseModel):
    id: str
    # Changes whenever the stored slot does; the editor sends it back on save.
    revision: str = ""
    device_id: str
    device_name: str | None = None
    device_gen: int
    source_kind: str
    source_idx: int
    event: str
    native_key: str
    enabled: bool
    name: str | None = None
    label: str
    urls: list[SlotUrl] = Field(default_factory=list)


class BuildRequest(BaseModel):
    target_device_id: str
    channel_id: str
    command: str
    params: dict[str, Any] = Field(default_factory=dict)


class BuiltUrlResponse(BaseModel):
    url: str
    command: str
    channel_id: str
    channel_kind: str
    channel_idx: int
    params: dict[str, Any] = Field(default_factory=dict)
    summary: str


class ParseRequest(BaseModel):
    raw_url: str


class BuiltUrlSpec(BaseModel):
    """The server generates the URL; the client never composes one (SPEC §4)."""

    kind: Literal["built"]
    target_device_id: str
    channel_id: str
    command: str
    params: dict[str, Any] = Field(default_factory=dict)


class HaWebhookSpec(BaseModel):
    kind: Literal["ha_webhook"]
    webhook_id: str


class RawExternalSpec(BaseModel):
    """Only allowed for hosts that are not inventoried devices (SPEC §5.1)."""

    kind: Literal["raw_external"]
    url: str


UrlSpec = Annotated[
    BuiltUrlSpec | HaWebhookSpec | RawExternalSpec, Field(discriminator="kind")
]


class SlotUpdate(BaseModel):
    enabled: bool
    urls: list[UrlSpec] = Field(default_factory=list)
    # Removing the last URL of a Gen2/3 slot deletes the webhook (SPEC §5.3).
    confirm_delete: bool = False
    # The slot state the editor loaded, so a re-scan in the meantime is caught
    # instead of silently overwritten (SPEC §5.4).
    expect_revision: str | None = None


class UrlTestRequest(BaseModel):
    url: str


class UrlTestResult(BaseModel):
    status_code: int | None = None
    elapsed_ms: int
    body_snippet: str = ""
    error: str | None = None
    simulated: bool = False


class AppSettings(BaseModel):
    ha_base_url: str | None = None


class Health(BaseModel):
    status: str
    version: str
    demo: bool


class ScanStarted(BaseModel):
    scan_id: str


class ScanStatus(BaseModel):
    status: Literal["running", "done", "error"]
    found: int = 0
    errors: list[str] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)
    method: str
    started_at: str
    ended_at: str | None = None


class RescanResult(BaseModel):
    ok: bool
    online: bool
    error: str | None = None


class Credentials(BaseModel):
    username: str
    password: str


class LayoutEntry(BaseModel):
    node_id: str
    x: float
    y: float


class Ok(BaseModel):
    ok: bool = True


class ApiError(BaseModel):
    error: str
    detail: str | None = None


# --- Phase 3: bulk base configuration (SPEC §8) -------------------------------


class ConfigSetting(BaseModel):
    key: str
    label: str
    scope: Literal["device", "relay"]
    type: Literal["string", "enum", "number", "bool", "secret"]
    group: str
    options: list[str] = Field(default_factory=list)
    unit: str | None = None
    individual: bool = False
    generations: list[int] = Field(default_factory=list)


class ConfigCatalogue(BaseModel):
    settings: list[ConfigSetting]
    timezones: list[str]


class ConfigTarget(BaseModel):
    device_id: str
    # Relay settings: this channel, or every relay of the device when absent.
    channel_id: str | None = None
    values: dict[str, Any] = Field(default_factory=dict, repr=False)


class ConfigPlanRequest(BaseModel):
    targets: list[ConfigTarget] = Field(min_length=1)


class ConfigChange(BaseModel):
    key: str
    label: str
    channel_id: str | None = None
    channel_label: str | None = None
    before: Any = Field(default=None, serialization_alias="from")
    after: Any = Field(default=None, serialization_alias="to")
    # A password: `from` and `to` are always null.
    secret: bool = False
    result: Literal["pending", "verified", "sent", "failed", "not_written", "unknown"] = "pending"
    detail: str | None = None


class ConfigSkipped(BaseModel):
    key: str
    label: str
    channel_id: str | None = None
    channel_label: str | None = None
    reason: str


class ConfigDevicePlan(BaseModel):
    device_id: str
    name: str | None = None
    ip: str
    gen: int
    changes: list[ConfigChange] = Field(default_factory=list)
    skipped: list[ConfigSkipped] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # The device could not be read, so nothing is planned for it.
    error: str | None = None
    needs_restart: bool = False


class ReplacementInfo(BaseModel):
    """What a plan or job of a replacement says beyond the changes (SPEC §9.3)."""

    # None until the job has started and there is something to roll back.
    id: str | None = None
    # A restore has the same device on both sides (SPEC §9.5).
    kind: Literal["replace", "rollback", "restore"]
    old_id: str
    old_name: str | None = None
    new_id: str
    address: Literal["takeover", "keep"]
    target_ip: str | None = None
    # The new device already had a name or an enabled action.
    overwrites: bool = False
    # What only the user can do afterwards.
    todo: list[str] = Field(default_factory=list)
    state: Literal["running", "done", "partial", "failed", "rolled_back"] | None = None


class ConfigPlan(BaseModel):
    plan_id: str
    devices: list[ConfigDevicePlan]
    simulated: bool = False
    replacement: ReplacementInfo | None = None


class ConfigApplyRequest(BaseModel):
    plan_id: str
    restart: bool = False


class ConfigJobStarted(BaseModel):
    job_id: str


class ConfigJobDevice(BaseModel):
    device_id: str
    name: str | None = None
    ip: str
    state: Literal["pending", "running", "ok", "partial", "failed", "skipped"]
    changes: list[ConfigChange] = Field(default_factory=list)
    skipped: list[ConfigSkipped] = Field(default_factory=list)
    error: str | None = None
    restart_required: bool = False
    restarted: bool = False


class ConfigJob(BaseModel):
    job_id: str
    status: Literal["running", "done"]
    devices: list[ConfigJobDevice]
    simulated: bool = False
    replacement: ReplacementInfo | None = None


# --- Phase 4: replacing a device (SPEC §9.3) -----------------------------------


class ReplaceRequest(BaseModel):
    old_id: str
    new_id: str
    # The latest one when absent.
    snapshot_id: str | None = None
    address: Literal["takeover", "keep"]
    mqtt_pass: str | None = Field(default=None, repr=False, max_length=255)
    # Keys of changes to leave out, after a device refused them.
    accept: list[str] = Field(default_factory=list)


class SnapshotInfo(BaseModel):
    """A saved configuration, described without showing it."""

    id: str
    taken_at: str
    pinned: bool
    mode: str | None = None
    static_ip: str | None = None
    # What is different from the next newer one; empty for the latest.
    summary: list[str] = Field(default_factory=list)


# --- Phase 4: repairing links (SPEC §9.4) ---------------------------------------


class LinkCandidate(BaseModel):
    """A device a URL may be meant for."""

    device_id: str
    name: str
    ip: str | None = None
    # The device that has the address now.
    current: bool = False
    # The URL as it would become; absent, with a reason, when that is not possible.
    new_url: str | None = None
    reason: str | None = None


class LinkIssue(BaseModel):
    url_id: str
    kind: Literal["broken", "suspicious", "unknown"]
    slot_id: str
    slot_label: str
    device_id: str
    device_name: str | None = None
    # The device that holds the action: only then can it be changed.
    online: bool
    enabled: bool
    raw_url: str
    reason: str
    candidates: list[LinkCandidate] = Field(default_factory=list)


class LinkRepairs(BaseModel):
    broken: list[LinkIssue] = Field(default_factory=list)
    suspicious: list[LinkIssue] = Field(default_factory=list)
    unknown: list[LinkIssue] = Field(default_factory=list)


class LinkRepair(BaseModel):
    url_id: str
    target_device_id: str


class LinkPlanRequest(BaseModel):
    repairs: list[LinkRepair] = Field(min_length=1)


class LinkKeepRequest(BaseModel):
    url_id: str


class RestoreRequest(BaseModel):
    device_id: str
    snapshot_id: str
    mqtt_pass: str | None = Field(default=None, repr=False, max_length=255)
    accept: list[str] = Field(default_factory=list)


class BackupImported(BaseModel):
    """What an import brought in, and where the copy of what was here is."""

    mode: Literal["replace", "merge"]
    devices: int
    snapshots: int
    credentials: int
    saved: str
    # The scan that follows; none in demo mode.
    scan_id: str | None = None


class ReplacementRecord(BaseModel):
    id: str
    old_id: str
    old_name: str | None = None
    new_id: str
    new_name: str | None = None
    started_at: str
    state: Literal["running", "done", "partial", "failed", "rolled_back"]
    address: Literal["takeover", "keep"]
    can_roll_back: bool
