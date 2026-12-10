/**
 * 模拟器入口：先同步注入宿主 mock，再动态加载插件主模块——
 * 顺序保证 SDK 初始化时 flutter_inappwebview 已存在，与真实 Even App 一致。
 */
import { installEvenHostMock, type GestureKind, type GestureSource } from './mock';
import type { NavigationFix } from '../src/types';

function $(id: string): HTMLElement {
  const el = document.getElementById(id);
  if (!el) throw new Error(`harness 元素缺失: ${id}`);
  return el;
}

function $sel(id: string): HTMLSelectElement {
  return $(id) as HTMLSelectElement;
}

const logEl = $('mockLog');
const micStateEl = $('micState');

function log(line: string): void {
  const ts = new Date().toLocaleTimeString('zh-CN', { hour12: false });
  const row = document.createElement('div');
  row.innerHTML = `<span class="t">[${ts}]</span> `;
  row.appendChild(document.createTextNode(line));
  logEl.appendChild(row);
  logEl.scrollTop = logEl.scrollHeight;
  while (logEl.childElementCount > 300) logEl.firstElementChild?.remove();
}

// 1) 注入宿主 mock（必须在插件 bundle 之前）
const mock = installEvenHostMock({
  screen: $('glassesScreen'),
  onLog: log,
  onMicState: (open) => {
    micStateEl.textContent = open ? 'on (16kHz s16le -> audioEvent)' : 'off';
  },
});

const gpsSource = $sel('gpsSource');
const gpsTrace = $('gpsTrace') as HTMLTextAreaElement;
const gpsStatus = $('gpsStatus');
let trace: Omit<NavigationFix, 'timestamp'>[] = [];
let traceIndex = 0;
let traceTimer: number | undefined;

function pauseTrace(): void {
  window.clearInterval(traceTimer);
  traceTimer = undefined;
}

function showTracePoint(index: number): void {
  const point = trace[index];
  if (point) {
    traceIndex = index;
    mock.pushLocation(point);
    gpsStatus.textContent = `${index + 1} / ${trace.length} · ${point.latitude}, ${point.longitude} · ±${point.accuracy} m`;
  } else {
    pauseTrace();
    gpsStatus.textContent = '轨迹播放完毕';
  }
}

function loadTrace(): void {
  pauseTrace();
  const points = gpsTrace.value.split('\n').map(line => line.trim()).filter(Boolean).map(line => {
    const [latitude, longitude, accuracy = 8, ...extra] = line.split(',').map(value => value.trim() ? Number(value) : NaN);
    if (![latitude, longitude, accuracy].every(Number.isFinite) || Math.abs(latitude) > 90 ||
        Math.abs(longitude) > 180 || accuracy < 0 || extra.length) return null;
    return { latitude, longitude, accuracy };
  });
  if (!points.length || points.some(point => point === null)) {
    gpsStatus.textContent = '请输入有效坐标，每行一组';
    return;
  }
  trace = points.filter(point => point !== null);
  showTracePoint(0);
  gpsSource.value = 'replay';
  mock.setLocationSource('replay');
}

gpsSource.addEventListener('change', () => {
  if (gpsSource.value === 'replay') loadTrace();
  else {
    pauseTrace();
    mock.setLocationSource('browser');
    gpsStatus.textContent = '已切换到浏览器定位';
  }
});
$('gpsSet').addEventListener('click', loadTrace);
$('gpsNext').addEventListener('click', () => {
  if (gpsSource.value === 'replay' && trace.length) showTracePoint(traceIndex + 1);
});
$('gpsPlay').addEventListener('click', () => {
  if (gpsSource.value !== 'replay' || !trace.length || traceTimer !== undefined) return;
  traceTimer = window.setInterval(() => showTracePoint(traceIndex + 1), 1000);
});
$('gpsPause').addEventListener('click', pauseTrace);

// 2) 手势：5 种 × 4 个来源。以前只有单击/双击两个按钮，
//    分不清左右镜腿与 R1 戒指，也从来没测过滑动与长按。
$('btnGesture').addEventListener('click', () => {
  mock.simulateGesture($sel('gestureKind').value as GestureKind, $sel('gestureSource').value as GestureSource);
});

// 3) 生命周期：前台进出与真正的退出必须分开测 —— 混为一谈正是"瞥一眼别的就永久断连"的成因
$('btnFgExit').addEventListener('click', () => mock.simulateForegroundExit());
$('btnFgEnter').addEventListener('click', () => mock.simulateForegroundEnter());
$('btnExit').addEventListener('click', () => mock.simulateExit(false));
$('btnAbnormal').addEventListener('click', () => mock.simulateExit(true));
$('btnDrop').addEventListener('click', () => mock.killSockets());
$('btnBattery').addEventListener('click', () => {
  mock.pushDeviceStatus({ batteryLevel: 12, isWearing: true });
});
$('btnUnworn').addEventListener('click', () => {
  mock.pushDeviceStatus({ isWearing: false });
});
// 遥测通路上最容易错的一条：戒指与眼镜走同一套 deviceStatusChanged，
// DeviceStatus 里只有 sn、没有 model。插件必须靠 getDeviceInfo() 的型号 + sn 比对
// 把它挡掉，否则网关会把 41% 的戒指电量当成眼镜电量报给 MCP。
$('btnRing').addEventListener('click', () => mock.pushRingStatus());

// 4) 故障注入
function bindCheck(id: string, apply: (on: boolean) => void): void {
  const el = $(id) as HTMLInputElement;
  el.addEventListener('change', () => {
    apply(el.checked);
    log(`fault switch ${id} -> ${el.checked ? 'on' : 'off'}`);
  });
}
bindCheck('fxUpgradeFail', (on) => (mock.faults.upgradeOk = on ? false : null));
bindCheck('fxMicDenied', (on) => (mock.faults.micDenied = on));
bindCheck('fxHang', (on) => (mock.faults.bridgeHang = on));
$('fxDelay').addEventListener('change', (ev) => {
  mock.faults.bridgeDelayMs = Number((ev.target as HTMLInputElement).value) || 0;
  log(`simulated BLE round-trip delay -> ${mock.faults.bridgeDelayMs}ms`);
});
$('btnStats').addEventListener('click', () => {
  log(`stats: ${JSON.stringify(mock.stats)}`);
  log(`actual on-screen text: ${JSON.stringify(mock.screenText())}`);
});

async function simulatorUrl(): Promise<string | undefined> {
  const alternate = new URL(location.href);
  const switchMode = $('simulatorMode') as HTMLAnchorElement;
  if (alternate.searchParams.get('mode') === 'pair') {
    alternate.searchParams.delete('mode');
    switchMode.textContent = '返回文字测试';
    switchMode.href = alternate.href;
    return undefined;
  }
  alternate.searchParams.set('mode', 'pair');
  switchMode.href = alternate.href;
  const res = await fetch('/simulator/status', { cache: 'no-store' });
  if (!res.ok) throw new Error('模拟器连接失败，请检查 Tailscale 连接后刷新');
  if (!res.headers.get('content-type')?.includes('application/json')) throw new Error('当前服务没有文字模拟器入口，请打开 Lens Gateway 的模拟器链接。');
  const config = await res.json();
  if (config.direct !== true) throw new Error('模拟器暂不可用');
  if (config.pairingPort) {
    alternate.port = String(config.pairingPort);
    switchMode.href = alternate.href;
  }
  const key = 'lens-simulator-id';
  const id = sessionStorage.getItem(key) ?? crypto.randomUUID().replace(/-/g, '');
  sessionStorage.setItem(key, id);
  const url = new URL(config.socketPath || '/ws', location.origin);
  url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  url.searchParams.set('id', id);
  return url.href;
}

async function start(): Promise<void> {
  const plugin = await import('../src/main');
  const url = await simulatorUrl();
  const form = $('simulatorTextForm') as HTMLFormElement;
  const input = $('simulatorText') as HTMLInputElement;
  const send = $('simulatorTextSend') as HTMLButtonElement;
  const status = $('simulatorTextStatus');
  form.hidden = false;
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    if (plugin.sendSimulatorText(input.value)) {
      input.value = '';
      status.hidden = true;
    } else {
      status.textContent = '请先连接或结束录音。';
      status.hidden = false;
    }
  });
  await plugin.bootstrap({
    url,
    onState(state) {
      send.disabled = state !== 'online';
    },
  });
  log('plugin bundle loaded');
  // 给插件留出订阅 onDeviceStatusChanged 的时间再推初始设备状态
  window.setTimeout(() => mock.pushDeviceStatus(), 1200);
}

void start().catch((err: unknown) => {
  const message = err instanceof Error ? err.message : String(err);
  $('simulatorTextForm').hidden = false;
  $('simulatorTextStatus').hidden = false;
  $('simulatorTextStatus').textContent = message;
  log(`plugin failed to load: ${message}`);
});
