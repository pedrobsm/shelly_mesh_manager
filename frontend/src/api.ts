/** Typed client for the Phase 1 API (SPEC §2 contract, §3.6 surface). */

export type NodeType = 'shelly' | 'external' | 'unknown_shelly';
export type EdgeStatus = 'ok' | 'disabled' | 'dangling' | 'unparsed';

export type Port = {
  id: string;
  label: string;
  kind: string;
  active?: boolean;
};

export type GraphNode = {
  id: string;
  type: NodeType;
  label: string;
  model?: string;
  ip?: string;
  gen?: 1 | 2 | 3;
  online?: boolean;
  replaced?: boolean;
  inputs: Port[];
  outputs: Port[];
  position?: { x: number; y: number };
};

export type GraphEdge = {
  id: string;
  source: string;
  sourcePort: string;
  target: string;
  targetPort: string;
  command: string;
  params?: Record<string, number | string>;
  status: EdgeStatus;
  rawUrl: string;
};

export type Graph = { nodes: GraphNode[]; edges: GraphEdge[] };

export type ActionUrl = { id: string; position: number; raw_url: string };

export type ActionSlot = {
  id: string;
  source_kind: string;
  source_idx: number;
  event: string;
  native_key: string;
  enabled: boolean;
  name: string | null;
  label: string;
  urls: ActionUrl[];
};

export type Channel = {
  id: string;
  kind: string;
  idx: number;
  name: string | null;
  label: string;
  /** Commands the builder can emit for this channel, with their parameters. */
  commands: Record<string, string[]>;
};

export type Device = {
  id: string;
  ip: string;
  gen: number;
  model: string;
  name: string | null;
  fw_version: string | null;
  profile: string | null;
  auth_required: boolean;
  online: boolean;
  first_seen: string;
  last_seen: string;
  /** 'replaced' devices keep their history but are no longer scanned (SPEC §9.3). */
  status: 'active' | 'replaced';
  replaced_by: string | null;
  channels: Channel[];
  slots: ActionSlot[];
};

export type DeviceDetail = Device & {
  raw_info: Record<string, unknown> | null;
  has_credentials: boolean;
  snapshot_count: number;
  last_snapshot_at: string | null;
};

export type RescanResult = { ok: boolean; online: boolean; error: string | null };

// --- Phase 2: the guided action builder (SPEC §4, §5.1) ----------------------

export type UrlParse = {
  raw_url: string;
  target_type: NodeType;
  status: EdgeStatus;
  command: string;
  label: string;
  params: Record<string, number | string>;
  target_device_id: string | null;
  target_device_name: string | null;
  channel_id: string | null;
  channel_label: string | null;
  external_host: string | null;
  external_path: string | null;
  webhook_id: string | null;
  summary: string;
};

export type SlotUrl = ActionUrl & { parsed: UrlParse };

export type SlotDetail = {
  id: string;
  revision: string;
  device_id: string;
  device_name: string | null;
  device_gen: number;
  source_kind: string;
  source_idx: number;
  event: string;
  native_key: string;
  enabled: boolean;
  name: string | null;
  label: string;
  urls: SlotUrl[];
};

export type UrlSpec =
  | {
      kind: 'built';
      target_device_id: string;
      channel_id: string;
      command: string;
      params: Record<string, number | string>;
    }
  | { kind: 'ha_webhook'; webhook_id: string }
  | { kind: 'raw_external'; url: string };

export type SlotUpdate = {
  enabled: boolean;
  urls: UrlSpec[];
  expect_revision?: string;
  confirm_delete?: boolean;
};

export type BuiltUrl = {
  url: string;
  command: string;
  channel_id: string;
  channel_kind: string;
  channel_idx: number;
  params: Record<string, number | string>;
  summary: string;
};

export type UrlTestResult = {
  status_code: number | null;
  elapsed_ms: number;
  body_snippet: string;
  error: string | null;
  simulated: boolean;
};

export type AppSettings = { ha_base_url: string | null };

// --- Phase 3: bulk base configuration (SPEC §8) -------------------------------

export type ConfigValue = string | number | boolean | null;

export type ConfigSetting = {
  key: string;
  label: string;
  scope: 'device' | 'relay';
  type: 'string' | 'enum' | 'number' | 'bool' | 'secret';
  group: string;
  options: string[];
  unit: string | null;
  individual: boolean;
  generations: number[];
};

export type ConfigCatalogue = { settings: ConfigSetting[]; timezones: string[] };

export type ConfigTarget = {
  device_id: string;
  channel_id?: string;
  values: Record<string, ConfigValue>;
};

export type ConfigChange = {
  key: string;
  label: string;
  channel_id: string | null;
  channel_label: string | null;
  from: ConfigValue;
  to: ConfigValue;
  secret: boolean;
  result: 'pending' | 'verified' | 'sent' | 'failed' | 'not_written' | 'unknown';
  detail: string | null;
};

export type ConfigSkipped = {
  key: string;
  label: string;
  channel_id: string | null;
  channel_label: string | null;
  reason: string;
};

export type ConfigDevicePlan = {
  device_id: string;
  name: string | null;
  ip: string;
  gen: number;
  changes: ConfigChange[];
  skipped: ConfigSkipped[];
  warnings: string[];
  error: string | null;
  needs_restart: boolean;
};

export type ConfigPlan = {
  plan_id: string;
  devices: ConfigDevicePlan[];
  simulated: boolean;
  replacement: ReplacementInfo | null;
};

export type ConfigJobDevice = {
  device_id: string;
  name: string | null;
  ip: string;
  state: 'pending' | 'running' | 'ok' | 'partial' | 'failed' | 'skipped';
  changes: ConfigChange[];
  skipped: ConfigSkipped[];
  error: string | null;
  restart_required: boolean;
  restarted: boolean;
};

export type ConfigJob = {
  job_id: string;
  status: 'running' | 'done';
  devices: ConfigJobDevice[];
  simulated: boolean;
  replacement: ReplacementInfo | null;
};

// --- Phase 4: replacing a device (SPEC §9.3) ----------------------------------

export type AddressChoice = 'takeover' | 'keep';
export type ReplacementState = 'running' | 'done' | 'partial' | 'failed' | 'rolled_back';

/** What a plan or job of a replacement says beyond its changes. */
export type ReplacementInfo = {
  id: string | null;
  kind: 'replace' | 'rollback' | 'restore';
  old_id: string;
  old_name: string | null;
  new_id: string;
  address: AddressChoice;
  target_ip: string | null;
  overwrites: boolean;
  todo: string[];
  state: ReplacementState | null;
};

export type ReplaceRequest = {
  old_id: string;
  new_id: string;
  snapshot_id?: string;
  address: AddressChoice;
  mqtt_pass?: string;
  accept?: string[];
};

export type RestoreRequest = {
  device_id: string;
  snapshot_id: string;
  mqtt_pass?: string;
  accept?: string[];
};

export type BackupImported = {
  mode: 'replace' | 'merge';
  devices: number;
  snapshots: number;
  credentials: number;
  /** The copy of what was here before, in /data/backups. */
  saved: string;
  scan_id: string | null;
};

export type SnapshotInfo = {
  id: string;
  taken_at: string;
  pinned: boolean;
  mode: string | null;
  static_ip: string | null;
  summary: string[];
};

export type ReplacementRecord = {
  id: string;
  old_id: string;
  old_name: string | null;
  new_id: string;
  new_name: string | null;
  started_at: string;
  state: ReplacementState;
  address: AddressChoice;
  can_roll_back: boolean;
};

// --- Phase 4: repairing links (SPEC §9.4) --------------------------------------

/** A device an action may be meant for. */
export type LinkCandidate = {
  device_id: string;
  name: string;
  ip: string | null;
  /** It has the address now. */
  current: boolean;
  new_url: string | null;
  reason: string | null;
};

export type LinkIssue = {
  url_id: string;
  kind: 'broken' | 'suspicious' | 'unknown';
  slot_id: string;
  slot_label: string;
  device_id: string;
  device_name: string | null;
  online: boolean;
  enabled: boolean;
  raw_url: string;
  reason: string;
  candidates: LinkCandidate[];
};

export type LinkRepairs = Record<'broken' | 'suspicious' | 'unknown', LinkIssue[]>;

/** An action on another device that calls this one (SPEC §9.1). */
export type DeviceReference = {
  slot_id: string;
  slot_label: string;
  device_id: string;
  device_name: string | null;
  enabled: boolean;
  raw_url: string;
};

/** An API error that carries the server's {error, detail, ...} body. */
export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code: string,
    readonly body: Record<string, unknown>,
  ) {
    super(message);
  }
}

export type Health = { status: string; version: string; demo: boolean };
export type ScanStatus = {
  status: 'running' | 'done' | 'error';
  found: number;
  errors: string[];
  notices: string[];
  method: string;
  started_at: string;
  ended_at: string | null;
};

/** Relative to the document base so the app also works behind an Ingress prefix. */
const base = new URL('api/', document.baseURI).toString();

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(base + path, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  });
  if (!response.ok) {
    let message = `HTTP ${response.status}`;
    let body: Record<string, unknown> = {};
    try {
      body = await response.json();
      message = (body.detail as string) || (body.error as string) || message;
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(message, response.status, (body.error as string) ?? 'http_error', body);
  }
  return (await response.json()) as T;
}

export const api = {
  health: () => request<Health>('health'),
  graph: (replaced = false) => request<Graph>(replaced ? 'graph?replaced=1' : 'graph'),
  devices: () => request<Device[]>('devices'),
  device: (id: string) => request<DeviceDetail>(`devices/${encodeURIComponent(id)}`),
  startScan: (scope: 'full' | 'known' = 'full') =>
    request<{ scan_id: string }>(`scan?scope=${scope}`, { method: 'POST' }),
  scanStatus: (id: string) => request<ScanStatus>(`scan/${encodeURIComponent(id)}`),
  saveLayout: (entries: { node_id: string; x: number; y: number }[]) =>
    request<{ ok: boolean }>('layout', { method: 'PUT', body: JSON.stringify(entries) }),
  rescanDevice: (id: string) =>
    request<RescanResult>(`devices/${encodeURIComponent(id)}/rescan`, { method: 'POST' }),
  slot: (id: string) => request<SlotDetail>(`slots/${encodeURIComponent(id)}`),
  saveSlot: (id: string, update: SlotUpdate) =>
    request<SlotDetail>(`slots/${encodeURIComponent(id)}`, {
      method: 'PUT',
      body: JSON.stringify(update),
    }),
  buildUrl: (spec: Extract<UrlSpec, { kind: 'built' }>) =>
    request<BuiltUrl>('url/build', {
      method: 'POST',
      body: JSON.stringify({
        target_device_id: spec.target_device_id,
        channel_id: spec.channel_id,
        command: spec.command,
        params: spec.params,
      }),
    }),
  testUrl: (url: string) =>
    request<UrlTestResult>('url/test', { method: 'POST', body: JSON.stringify({ url }) }),
  configSettings: () => request<ConfigCatalogue>('config/settings'),
  configPlan: (targets: ConfigTarget[]) =>
    request<ConfigPlan>('config/plan', { method: 'POST', body: JSON.stringify({ targets }) }),
  configApply: (plan_id: string, restart: boolean) =>
    request<{ job_id: string }>('config/apply', {
      method: 'POST',
      body: JSON.stringify({ plan_id, restart }),
    }),
  configJob: (id: string) => request<ConfigJob>(`config/jobs/${encodeURIComponent(id)}`),
  configRevert: (id: string) =>
    request<ConfigPlan>(`config/jobs/${encodeURIComponent(id)}/revert`, { method: 'POST' }),
  snapshots: (id: string) =>
    request<SnapshotInfo[]>(`devices/${encodeURIComponent(id)}/snapshots`),
  replacePlan: (body: ReplaceRequest) =>
    request<ConfigPlan>('replace/plan', { method: 'POST', body: JSON.stringify(body) }),
  replacements: () => request<ReplacementRecord[]>('replacements'),
  replacementRollback: (id: string) =>
    request<ConfigPlan>(`replacements/${encodeURIComponent(id)}/rollback`, { method: 'POST' }),
  restorePlan: (body: RestoreRequest) =>
    request<ConfigPlan>('restore/plan', { method: 'POST', body: JSON.stringify(body) }),
  /** The address of the download: a plain link, so that the browser saves it. */
  backupUrl: (credentials: boolean) => `${base}backup${credentials ? '?credentials=1' : ''}`,
  importBackup: (file: Blob, mode: 'replace' | 'merge') =>
    request<BackupImported>(`backup/import?mode=${mode}`, { method: 'POST', body: file }),
  linkRepairs: () => request<LinkRepairs>('links/repairs'),
  linkPlan: (repairs: { url_id: string; target_device_id: string }[]) =>
    request<ConfigPlan>('links/plan', { method: 'POST', body: JSON.stringify({ repairs }) }),
  linkKeep: (url_id: string) =>
    request<{ ok: boolean }>('links/keep', { method: 'POST', body: JSON.stringify({ url_id }) }),
  settings: () => request<AppSettings>('settings'),
  saveSettings: (ha_base_url: string | null) =>
    request<AppSettings>('settings', { method: 'PUT', body: JSON.stringify({ ha_base_url }) }),
  references: (id: string) =>
    request<DeviceReference[]>(`devices/${encodeURIComponent(id)}/references`),
  removeDevice: (id: string) =>
    request<{ ok: boolean }>(`devices/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  setCredentials: (id: string, username: string, password: string) =>
    request<{ ok: boolean }>(`devices/${encodeURIComponent(id)}/credentials`, {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
};
