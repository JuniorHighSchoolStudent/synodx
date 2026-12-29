import * as React from 'react';
import { Copy, Loader2, QrCode, Radio, Smartphone } from 'lucide-react';
import {
  createPairChallenge,
  fetchPairedDevices,
  fetchTunnelStatus,
  generateNginxSnippet,
  isAbortError,
  revokePairedDevice,
  saveTunnelPrefs,
  startTunnel,
  stopTunnel,
  type NginxSnippetResponse,
  type PairChallengeResponse,
  type PairRole,
  type PairedDevice,
  type TunnelPrefs,
  type TunnelProviderInfo,
  type TunnelStatusResponse,
} from '../../lib/interconnectApi';
import { describeApiError } from '../../lib/settingsApi';
import { UNKNOWN } from '../../lib/utils';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '../ui/card';
import { FORM_CONTROL_CLASS, SettingSwitchRow } from '../ui/form-primitives';

const PAIR_ROLES: Array<{ id: PairRole; label: string }> = [
  { id: 'viewer', label: '只读观察者（Viewer）' },
  { id: 'operator', label: '协同操作员（Operator）' },
  { id: 'owner', label: '工作区所有者（Owner）' },
];

const TUNNEL_PROVIDER_OPTIONS: Array<{ id: string; label: string }> = [
  { id: 'custom_ssh', label: '自建 SSH 反向隧道' },
  { id: 'localhost_run', label: 'localhost.run 临时隧道' },
  { id: 'tailscale_serve', label: 'Tailscale Serve（私有 Tailnet）' },
  { id: 'tailscale_funnel', label: 'Tailscale Funnel（公网 HTTPS）' },
  { id: 'cloudflared', label: 'Cloudflare Tunnel' },
];

interface TunnelFormState {
  provider: string;
  sshTarget: string;
  publicBaseUrl: string;
  remotePort: string;
  sshPort: string;
  remoteBindHost: string;
  dockerNginx: boolean;
}

const DEFAULT_TUNNEL_FORM: TunnelFormState = {
  provider: 'custom_ssh',
  sshTarget: '',
  publicBaseUrl: '',
  remotePort: '18765',
  sshPort: '22',
  remoteBindHost: '127.0.0.1',
  dockerNginx: true,
};

function formatUnixSeconds(ts: number | null | undefined): string {
  if (typeof ts !== 'number' || !Number.isFinite(ts)) return UNKNOWN;
  return new Date(ts * 1000).toLocaleString();
}

function CopyButton({
  text,
  label = '复制',
  testId,
}: {
  text?: string;
  label?: string;
  testId?: string;
}) {
  const [copied, setCopied] = React.useState(false);
  if (!text) return null;
  const handleCopy = async () => {
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        await navigator.clipboard.writeText(text);
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1500);
      }
    } catch {
      setCopied(false);
    }
  };
  return (
    <Button
      size="sm"
      variant="outline"
      data-testid={testId}
      className="h-6 px-2 text-[10px]"
      onClick={() => { void handleCopy(); }}
    >
      <Copy className="h-3 w-3" />
      {copied ? '已复制' : label}
    </Button>
  );
}

function usePairedDevices(readOnly: boolean, refreshToken?: number) {
  const [devices, setDevices] = React.useState<PairedDevice[]>([]);
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const [reloadTick, setReloadTick] = React.useState(0);
  const seqRef = React.useRef(0);

  React.useEffect(() => {
    if (readOnly) {
      seqRef.current += 1;
      setDevices([]);
      setError(null);
      setLoading(false);
      return;
    }
    const seq = ++seqRef.current;
    const controller = new AbortController();
    setDevices([]);
    setLoading(true);
    setError(null);
    fetchPairedDevices(controller.signal)
      .then((res) => {
        if (seq !== seqRef.current) return;
        setDevices(Array.isArray(res.devices) ? res.devices : []);
        setLoading(false);
      })
      .catch((loadError: unknown) => {
        if (seq !== seqRef.current || isAbortError(loadError)) return;
        setDevices([]);
        setLoading(false);
        setError(describeApiError(loadError));
      });
    return () => controller.abort();
  }, [readOnly, refreshToken, reloadTick]);

  return { devices, loading, error, reload: () => setReloadTick((value) => value + 1) };
}

function DevicesList({
  devices,
  loading,
  error,
  readOnly,
  revokingId,
  onRevoke,
  onRefresh,
}: {
  devices: PairedDevice[];
  loading: boolean;
  error: string | null;
  readOnly: boolean;
  revokingId: string | null;
  onRevoke: (deviceId: string) => void;
  onRefresh: () => void;
}) {
  return (
    <div className="flex flex-col gap-2 border-t border-border-subtle pt-3" data-testid="f2-devices-list">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-xs font-semibold">已配对设备</h4>
        {!readOnly && (
          <div className="flex items-center gap-2">
            <span className="text-[10px] text-muted">共 {devices.length} 台</span>
            <Button
              size="sm"
              variant="ghost"
              className="h-6 px-2 text-[10px]"
              data-testid="f2-devices-refresh"
              disabled={loading}
              onClick={onRefresh}
            >
              刷新设备
            </Button>
          </div>
        )}
      </div>
      {readOnly ? (
        <p className="text-[11px] text-warning">只读视图不加载已配对设备列表（跳过 owner 专属接口）。</p>
      ) : loading ? (
        <div className="flex items-center gap-2 text-[11px] text-muted">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />正在加载已配对设备…
        </div>
      ) : error ? (
        <p className="text-[11px] text-danger">设备列表加载失败：{error}</p>
      ) : devices.length === 0 ? (
        <p className="text-[11px] text-muted">暂无已配对设备。</p>
      ) : (
        <div className="flex flex-col gap-1.5">
          {devices.map((device) => (
            <div
              key={device.device_id}
              data-testid="f2-device-row"
              data-device-id={device.device_id}
              className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border-subtle bg-surface px-2.5 py-1.5 text-[11px]"
            >
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="font-medium">{device.device_label ?? device.device_id}</span>
                  <Badge variant="outline">{device.role ?? UNKNOWN}</Badge>
                  <Badge variant={device.revoked ? 'danger' : 'success'}>
                    {device.revoked ? '已撤销' : '生效中'}
                  </Badge>
                </div>
                <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[10px] text-muted">
                  <code className="font-mono">{device.device_id}</code>
                  <span>配对时间：{formatUnixSeconds(device.paired_at)}</span>
                </div>
              </div>
              <Button
                size="sm"
                variant="destructive"
                data-testid="f2-device-revoke"
                data-device-id={device.device_id}
                disabled={readOnly || revokingId === device.device_id || device.revoked === true}
                onClick={() => onRevoke(device.device_id)}
              >
                {revokingId === device.device_id ? '撤销中…' : '撤销设备'}
              </Button>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function PairChallengePanel({ challenge }: { challenge: PairChallengeResponse }) {
  const qrSvg = typeof challenge.qr_svg === 'string' ? challenge.qr_svg : '';
  return (
    <div
      data-testid="f2-pair-challenge"
      className="flex flex-col gap-3 rounded-lg border border-border-subtle bg-surface-muted/40 p-3"
    >
      <div className="flex flex-wrap items-start gap-4">
        {qrSvg ? (
          <img
            data-testid="f2-pair-qr-img"
            src={`data:image/svg+xml;charset=utf-8,${encodeURIComponent(qrSvg)}`}
            alt="手机扫码配对二维码"
            className="h-44 w-44 shrink-0 rounded-md border border-border-subtle bg-white p-1.5"
          />
        ) : (
          <div className="flex h-44 w-44 shrink-0 items-center justify-center rounded-md border border-dashed border-border-subtle text-[11px] text-muted">
            服务端未返回二维码
          </div>
        )}
        <div className="flex min-w-[220px] flex-1 flex-col gap-2 text-[11px]">
          <div className="flex flex-wrap items-center gap-1.5">
            <Badge variant="accent">{challenge.role ?? UNKNOWN}</Badge>
            <span className="text-muted">
              有效期至 {formatUnixSeconds(challenge.expires_at)}
              {typeof challenge.ttl_sec === 'number' ? `（TTL ${challenge.ttl_sec} 秒）` : ''}
            </span>
          </div>
          <div className="flex flex-col gap-1">
            <span className="text-muted">一次性配对码</span>
            <div className="flex flex-wrap items-center gap-1.5">
              <code data-testid="f2-pair-code" className="break-all rounded bg-surface px-2 py-1 font-mono">
                {challenge.one_time_code ?? UNKNOWN}
              </code>
              <CopyButton text={challenge.one_time_code} label="复制配对码" testId="f2-pair-copy-code" />
            </div>
          </div>
          <div className="flex flex-col gap-1">
            <span className="text-muted">扫码链接</span>
            <div className="flex flex-wrap items-center gap-1.5">
              <code data-testid="f2-pair-scan-url" className="min-w-0 break-all rounded bg-surface px-2 py-1 font-mono text-[10px]">
                {challenge.scan_url ?? UNKNOWN}
              </code>
              <CopyButton text={challenge.scan_url} label="复制链接" testId="f2-pair-copy-url" />
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

export function PairingCard({
  redacted,
  refreshToken,
}: {
  redacted: boolean;
  refreshToken?: number;
}) {
  const readOnly = redacted;
  const [role, setRole] = React.useState<PairRole>('viewer');
  const [challenge, setChallenge] = React.useState<PairChallengeResponse | null>(null);
  const [generating, setGenerating] = React.useState(false);
  const [pairError, setPairError] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);
  const [revokingId, setRevokingId] = React.useState<string | null>(null);
  const devices = usePairedDevices(readOnly, refreshToken);

  const handleGenerate = async () => {
    if (readOnly || generating) return;
    setGenerating(true);
    setPairError(null);
    setNotice(null);
    try {
      const result = await createPairChallenge({ role, ttl_sec: 60 });
      setChallenge(result);
    } catch (error: unknown) {
      setChallenge(null);
      setPairError(`生成配对挑战失败：${describeApiError(error)}`);
    } finally {
      setGenerating(false);
    }
  };

  const handleRevoke = async (deviceId: string) => {
    if (readOnly || revokingId) return;
    setRevokingId(deviceId);
    setNotice(null);
    try {
      await revokePairedDevice(deviceId);
      setNotice(`已撤销设备：${deviceId}`);
      devices.reload();
    } catch (error: unknown) {
      setPairError(`撤销设备失败：${describeApiError(error)}`);
    } finally {
      setRevokingId(null);
    }
  };

  return (
    <Card data-testid="f2-pairing-card" className="flex flex-col">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Smartphone className="h-4 w-4 text-accent" />移动端扫码配对
        </CardTitle>
        <CardDescription>
          按角色签发 60 秒一次性扫码挑战；只读视图下自动隐藏并跳过设备台账读取。
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-1 flex-col gap-3.5">
        <div className="flex flex-wrap items-end gap-2.5">
          <label className="flex min-w-[200px] flex-1 flex-col gap-1.5">
            <span className="text-xs font-medium text-foreground/90">授权设备角色</span>
            <select
              data-testid="f2-pair-role"
              value={role}
              disabled={readOnly || generating}
              onChange={(event) => setRole(event.target.value as PairRole)}
              className={FORM_CONTROL_CLASS}
            >
              {PAIR_ROLES.map((option) => (
                <option key={option.id} value={option.id}>{option.label}</option>
              ))}
            </select>
          </label>
          <Button
            size="sm"
            variant="default"
            data-testid="f2-pair-generate"
            disabled={readOnly || generating}
            onClick={() => { void handleGenerate(); }}
          >
            {generating ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
            {generating ? '生成中…' : '生成扫码配对'}
          </Button>
        </div>
        {pairError && <p className="text-[11px] text-danger">{pairError}</p>}
        {notice && <p className="text-[11px] text-muted">{notice}</p>}
        {challenge ? (
          <PairChallengePanel challenge={challenge} />
        ) : (
          <div className="flex items-center gap-3 rounded-xl border border-dashed border-border-subtle/85 bg-surface-muted/20 px-3.5 py-3 text-[11px] text-muted">
            <span className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-border-subtle bg-surface text-muted">
              <QrCode className="h-4 w-4" />
            </span>
            <span>选择角色后点击「生成扫码配对」，系统将签发独立设备令牌二维码与一次性校验码。</span>
          </div>
        )}
        <DevicesList
          devices={devices.devices}
          loading={devices.loading}
          error={devices.error}
          readOnly={readOnly}
          revokingId={revokingId}
          onRevoke={(deviceId) => { void handleRevoke(deviceId); }}
          onRefresh={devices.reload}
        />
      </CardContent>
    </Card>
  );
}

function formFromPrefs(prefs?: TunnelPrefs): TunnelFormState {
  return {
    provider: typeof prefs?.provider === 'string' && prefs.provider
      ? prefs.provider
      : DEFAULT_TUNNEL_FORM.provider,
    sshTarget: typeof prefs?.ssh_target === 'string' ? prefs.ssh_target : '',
    publicBaseUrl: typeof prefs?.public_base_url === 'string' ? prefs.public_base_url : '',
    remotePort: typeof prefs?.remote_port === 'number'
      ? String(prefs.remote_port)
      : DEFAULT_TUNNEL_FORM.remotePort,
    sshPort: typeof prefs?.ssh_port === 'number' ? String(prefs.ssh_port) : DEFAULT_TUNNEL_FORM.sshPort,
    remoteBindHost: typeof prefs?.remote_bind_host === 'string' && prefs.remote_bind_host
      ? prefs.remote_bind_host
      : DEFAULT_TUNNEL_FORM.remoteBindHost,
    dockerNginx: typeof prefs?.docker_nginx === 'boolean'
      ? prefs.docker_nginx
      : DEFAULT_TUNNEL_FORM.dockerNginx,
  };
}

function parsePortField(raw: string): number | null {
  const text = raw.trim();
  if (!text) return null;
  const value = Number(text);
  if (!Number.isInteger(value) || value <= 0) return null;
  return value;
}

function buildTunnelPayload(
  form: TunnelFormState,
): { payload: Record<string, unknown>; error: string | null } {
  const payload: Record<string, unknown> = {
    provider: form.provider,
    docker_nginx: form.dockerNginx,
    remote_bind_host: form.remoteBindHost,
  };
  if (form.sshTarget.trim()) payload.ssh_target = form.sshTarget.trim();
  if (form.publicBaseUrl.trim()) payload.public_base_url = form.publicBaseUrl.trim();
  const remotePort = parsePortField(form.remotePort);
  if (remotePort === null || remotePort < 1024 || remotePort > 65535) {
    return { payload, error: 'remote_port 必须为 1024–65535 的整数' };
  }
  payload.remote_port = remotePort;
  if (form.sshPort.trim()) {
    const sshPort = parsePortField(form.sshPort);
    if (sshPort === null || sshPort > 65535) {
      return { payload, error: 'ssh_port 必须为 1–65535 的整数' };
    }
    payload.ssh_port = sshPort;
  }
  return { payload, error: null };
}

function useTunnelStatus(refreshToken?: number) {
  const [status, setStatus] = React.useState<TunnelStatusResponse | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [loadError, setLoadError] = React.useState<string | null>(null);
  const [form, setForm] = React.useState<TunnelFormState>(DEFAULT_TUNNEL_FORM);
  const seqRef = React.useRef(0);
  const initializedRef = React.useRef(false);

  React.useEffect(() => {
    const seq = ++seqRef.current;
    const controller = new AbortController();
    setLoadError(null);
    setLoading(true);
    fetchTunnelStatus(controller.signal)
      .then((res) => {
        if (seq !== seqRef.current) return;
        setStatus(res);
        if (!initializedRef.current) {
          initializedRef.current = true;
          setForm(formFromPrefs(res.saved_prefs));
        }
        setLoading(false);
      })
      .catch((error: unknown) => {
        if (seq !== seqRef.current || isAbortError(error)) return;
        setStatus(null);
        setLoading(false);
        setLoadError(describeApiError(error));
      });
    return () => controller.abort();
  }, [refreshToken]);

  const updateForm = React.useCallback((patch: Partial<TunnelFormState>) => {
    setForm((prev) => ({ ...prev, ...patch }));
  }, []);

  return { status, setStatus, loading, loadError, form, updateForm };
}

function useTunnelActions(params: {
  readOnly: boolean;
  form: TunnelFormState;
  setStatus: React.Dispatch<React.SetStateAction<TunnelStatusResponse | null>>;
}) {
  const { readOnly, form, setStatus } = params;
  const [busyAction, setBusyAction] = React.useState<string | null>(null);
  const [notice, setNotice] = React.useState<string | null>(null);
  const [actionError, setActionError] = React.useState<string | null>(null);
  const [nginxResult, setNginxResult] = React.useState<NginxSnippetResponse | null>(null);
  const [nginxError, setNginxError] = React.useState<string | null>(null);

  const run = async (action: string, task: () => Promise<void>) => {
    if (readOnly || busyAction) return;
    setBusyAction(action);
    setNotice(null);
    setActionError(null);
    try {
      await task();
    } finally {
      setBusyAction(null);
    }
  };

  const savePrefs = () => run('save', async () => {
    const built = buildTunnelPayload(form);
    if (built.error) {
      setActionError(built.error);
      return;
    }
    try {
      const res = await saveTunnelPrefs(built.payload);
      setStatus((prev) => ({ ...(prev ?? {}), saved_prefs: res.saved_prefs ?? built.payload }));
      setNotice('已保存隧道偏好');
    } catch (error: unknown) {
      setActionError(`保存偏好失败：${describeApiError(error)}`);
    }
  });

  const start = () => run('start', async () => {
    const built = buildTunnelPayload(form);
    if (built.error) {
      setActionError(built.error);
      return;
    }
    try {
      const res = await startTunnel(built.payload);
      setStatus((prev) => ({ ...(prev ?? {}), ...res, active: res.active === true }));
      setNotice(res.public_url ? `隧道已启动：${res.public_url}` : '隧道已启动');
    } catch (error: unknown) {
      setActionError(`启动隧道失败：${describeApiError(error)}`);
    }
  });

  const stop = () => run('stop', async () => {
    try {
      const res = await stopTunnel();
      setStatus((prev) => ({ ...(prev ?? {}), ...res, active: res.active === true }));
      setNotice('隧道已停止');
    } catch (error: unknown) {
      setActionError(`停止隧道失败：${describeApiError(error)}`);
    }
  });

  const generateNginx = () => run('nginx', async () => {
    const built = buildTunnelPayload(form);
    if (built.error) {
      setNginxError(built.error);
      return;
    }
    try {
      const res = await generateNginxSnippet(built.payload);
      setNginxResult(res);
      setNginxError(null);
    } catch (error: unknown) {
      setNginxResult(null);
      setNginxError(`生成 Nginx 配置失败：${describeApiError(error)}`);
    }
  });

  return {
    busyAction, notice, actionError, nginxResult, nginxError,
    savePrefs, start, stop, generateNginx,
  };
}

function TunnelPortFields({
  form,
  disabled,
  inputClass,
  onChange,
}: {
  form: TunnelFormState;
  disabled: boolean;
  inputClass: string;
  onChange: (patch: Partial<TunnelFormState>) => void;
}) {
  return (
    <div className="grid grid-cols-2 gap-3">
      <label className="flex flex-col gap-1.5" title="remote_port">
        <span className="text-xs font-medium text-foreground/90">远程转发端口</span>
        <input
          type="number"
          data-testid="f2-tunnel-remote-port"
          value={form.remotePort}
          min={1024}
          max={65535}
          disabled={disabled}
          onChange={(event) => onChange({ remotePort: event.target.value })}
          className={inputClass}
        />
      </label>
      <label className="flex flex-col gap-1.5" title="ssh_port">
        <span className="text-xs font-medium text-foreground/90">SSH 端口</span>
        <input
          type="number"
          data-testid="f2-tunnel-ssh-port"
          value={form.sshPort}
          min={1}
          max={65535}
          disabled={disabled}
          onChange={(event) => onChange({ sshPort: event.target.value })}
          className={inputClass}
        />
      </label>
    </div>
  );
}

function TunnelFormFields({
  form,
  disabled,
  providers,
  onChange,
}: {
  form: TunnelFormState;
  disabled: boolean;
  providers: TunnelProviderInfo[];
  onChange: (patch: Partial<TunnelFormState>) => void;
}) {
  const availability = new Map(providers.map((item) => [item.id ?? '', item.available !== false]));
  const inputClass = FORM_CONTROL_CLASS;
  return (
    <div className="flex flex-col gap-3">
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <label className="flex flex-col gap-1.5" title="provider">
          <span className="text-xs font-medium text-foreground/90">隧道接入方式</span>
          <select
            data-testid="f2-tunnel-provider"
            value={form.provider}
            disabled={disabled}
            onChange={(event) => onChange({ provider: event.target.value })}
            className={inputClass}
          >
            {TUNNEL_PROVIDER_OPTIONS.map((option) => (
              <option key={option.id} value={option.id}>
                {option.label}
                {providers.length > 0 && availability.get(option.id) === false ? '（未安装客户端）' : ''}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1.5" title="public_base_url">
          <span className="text-xs font-medium text-foreground/90">公网访问基地址</span>
          <input
            type="text"
            data-testid="f2-tunnel-public-url"
            value={form.publicBaseUrl}
            disabled={disabled}
            placeholder="https://example.com/synodx"
            onChange={(event) => onChange({ publicBaseUrl: event.target.value })}
            className={`${inputClass} font-mono`}
          />
        </label>
        <label className="flex flex-col gap-1.5" title="ssh_target">
          <span className="text-xs font-medium text-foreground/90">SSH 目标主机</span>
          <input
            type="text"
            data-testid="f2-tunnel-ssh-target"
            value={form.sshTarget}
            disabled={disabled}
            placeholder="root@server.example.com"
            onChange={(event) => onChange({ sshTarget: event.target.value })}
            className={`${inputClass} font-mono`}
          />
        </label>
        <TunnelPortFields
          form={form}
          disabled={disabled}
          inputClass={`${inputClass} font-mono`}
          onChange={onChange}
        />
      </div>
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        <label className="flex flex-col gap-1.5" title="remote_bind_host">
          <span className="text-xs font-medium text-foreground/90">远端监听绑定地址</span>
          <select
            data-testid="f2-tunnel-bind-host"
            value={form.remoteBindHost}
            disabled={disabled}
            onChange={(event) => onChange({ remoteBindHost: event.target.value })}
            className={`${inputClass} font-mono`}
          >
            <option value="127.0.0.1">127.0.0.1（宿主机回环）</option>
            <option value="172.17.0.1">172.17.0.1（Docker 网桥）</option>
          </select>
        </label>
        <div className="flex flex-col justify-end">
          <SettingSwitchRow
            label="Docker 容器反代适配"
            protocolKey="docker_nginx"
            testId="f2-tunnel-docker-nginx"
            checked={form.dockerNginx}
            disabled={disabled}
            compact
            onChange={(checked) => onChange({ dockerNginx: checked })}
          />
        </div>
      </div>
    </div>
  );
}

function NginxPreview({
  result,
  error,
}: {
  result: NginxSnippetResponse | null;
  error: string | null;
}) {
  if (error) {
    return (
      <div className="rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
        {error}
      </div>
    );
  }
  if (!result) return null;
  return (
    <div className="flex flex-col gap-1.5">
      <pre
        data-testid="f2-tunnel-nginx-output"
        className="max-h-64 overflow-auto whitespace-pre-wrap break-all rounded-md border border-border-subtle bg-surface-muted p-2.5 font-mono text-[10px]"
      >
        {result.nginx_conf ?? ''}
      </pre>
      {result.ssh_command_preview && (
        <div className="break-all text-[10px] text-muted">
          SSH 命令预览：<code className="font-mono">{result.ssh_command_preview}</code>
        </div>
      )}
      {result.docker_compose_note && (
        <div className="text-[10px] text-muted">{result.docker_compose_note}</div>
      )}
    </div>
  );
}

function TunnelActionButtons({
  disabled,
  active,
  busyAction,
  onSave,
  onStart,
  onStop,
  onNginx,
}: {
  disabled: boolean;
  active: boolean;
  busyAction: string | null;
  onSave: () => void;
  onStart: () => void;
  onStop: () => void;
  onNginx: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border-subtle/80 pt-3">
      <div className="flex flex-wrap gap-2">
        <Button
          size="sm"
          variant="default"
          data-testid="f2-tunnel-start"
          disabled={disabled || active}
          onClick={onStart}
        >
          {busyAction === 'start' ? '启动中…' : '启动隧道'}
        </Button>
        <Button
          size="sm"
          variant={active ? 'destructive' : 'outline'}
          data-testid="f2-tunnel-stop"
          disabled={disabled}
          onClick={onStop}
        >
          {busyAction === 'stop' ? '停止中…' : '停止隧道'}
        </Button>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button
          size="sm"
          variant="outline"
          data-testid="f2-tunnel-save-prefs"
          disabled={disabled}
          onClick={onSave}
        >
          {busyAction === 'save' ? '保存中…' : '保存偏好'}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          data-testid="f2-tunnel-nginx-btn"
          disabled={disabled}
          onClick={onNginx}
        >
          {busyAction === 'nginx' ? '生成中…' : '生成 Nginx 反代片段'}
        </Button>
      </div>
    </div>
  );
}

export function TunnelCard({
  redacted,
  refreshToken,
}: {
  redacted: boolean;
  refreshToken?: number;
}) {
  const readOnly = redacted;
  const tunnel = useTunnelStatus(refreshToken);
  const actions = useTunnelActions({
    readOnly,
    form: tunnel.form,
    setStatus: tunnel.setStatus,
  });
  const active = tunnel.status?.active === true;
  const providers = Array.isArray(tunnel.status?.providers) ? tunnel.status.providers : [];
  const disabled = readOnly || actions.busyAction !== null;
  return (
    <Card data-testid="f2-tunnel-card">
      <CardHeader className="flex-row flex-wrap items-center justify-between gap-2">
        <div className="flex flex-col gap-1">
          <CardTitle className="flex items-center gap-2">
            <Radio className="h-4 w-4 text-accent" />外网隧道
          </CardTitle>
          <CardDescription>
            管理公网隧道偏好、启停状态与 Nginx 反向代理片段；只读视图仅可查看状态。
          </CardDescription>
        </div>
        <div className="flex items-center gap-1.5">
          {tunnel.loading && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted" />}
          <Badge variant={active ? 'success' : 'outline'} data-testid="f2-tunnel-status">
            {active ? '运行中' : '未启动'}
          </Badge>
        </div>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        {tunnel.loadError && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            隧道状态加载失败：{tunnel.loadError}
          </div>
        )}
        {active && tunnel.status?.public_url && (
          <div className="flex flex-wrap items-center gap-2 rounded-md border border-success/30 bg-success/10 px-2.5 py-1.5 text-[11px]">
            <span className="text-muted">公网地址</span>
            <code data-testid="f2-tunnel-public-url" className="break-all font-mono">
              {tunnel.status.public_url}
            </code>
            <CopyButton text={tunnel.status.public_url} label="复制" testId="f2-tunnel-copy-url" />
            {tunnel.status.provider && <Badge variant="outline">{tunnel.status.provider}</Badge>}
          </div>
        )}
        {actions.actionError && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            {actions.actionError}
          </div>
        )}
        {actions.notice && <p className="text-[11px] text-muted">{actions.notice}</p>}
        <TunnelFormFields
          form={tunnel.form}
          disabled={disabled}
          providers={providers}
          onChange={tunnel.updateForm}
        />
        <TunnelActionButtons
          disabled={disabled}
          active={active}
          busyAction={actions.busyAction}
          onSave={() => { void actions.savePrefs(); }}
          onStart={() => { void actions.start(); }}
          onStop={() => { void actions.stop(); }}
          onNginx={() => { void actions.generateNginx(); }}
        />
        <NginxPreview result={actions.nginxResult} error={actions.nginxError} />
      </CardContent>
    </Card>
  );
}
