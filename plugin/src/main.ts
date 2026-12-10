/**
 * 装配层。启动顺序：UI 先行 → bridge 等待（3s 超时提示"未在 Even App 内"但 UI 仍可用）
 * → 容器创建 → WS 连接 → hello_ok 的 resume 帧直接渲染。
 */
import { t } from './strings';
import type { DeviceStatus } from '@evenrealities/even_hub_sdk';
import { connectBridge, GlassesController, type InputGesture } from './glasses';
import { GLYPHS, HUD_TEXT } from './hud';
import { PttController } from './ptt';
import { ConfigStore } from './store';
import type { FrameContainers } from './types';
import { NavigationTracker } from './navigation-location';
import { defaultGatewayUrl, LensUi } from './ui';
import { LensClient, SessionControlError, type ConnState } from './ws';

/** 看门狗文案与字形都来自共享 HUD 契约（字形已按 G2 字库校验）。 */
const WATCHDOG_STATUS = HUD_TEXT.linkLost;

const store = new ConfigStore();
let glasses: GlassesController | null = null;
let gatewayUrl = '';

interface SimulatorOptions {
  url?: string;
  onState: (state: ConnState) => void;
}

let simulator: SimulatorOptions | undefined;
/** 最近一帧，用于从前台交互层返回时重绘（overlay 可能盖过画面）。 */
let lastFrame: FrameContainers | null = null;
let lastFrameState = '';

function deviceName(): string {
  const ua = navigator.userAgent;
  const platform = /iPhone|iPad/.test(ua) ? 'iOS' : /Android/.test(ua) ? 'Android' : 'Web';
  return `OpenClaw Lens (${platform}) / Even App`;
}

const CONN_TEXT: Record<ConnState, [string, 'online' | 'bad' | 'plain']> = {
  idle: [t.connIdle, 'plain'],
  connecting: [t.connConnecting, 'plain'],
  authing: [t.connAuthing, 'plain'],
  online: [t.connOnline, 'online'],
  reconnecting: [t.connReconnecting, 'bad'],
  unpaired: [t.connUnpaired, 'bad'],
};

const ui = new LensUi({
  onPairSubmit(url, code) {
    gatewayUrl = url;
    client.startPairing(url, code, deviceName());
  },
  onPttStart() {
    ptt.start('button');
  },
  onPttStop() {
    ptt.stop();
  },
  onPttCancel() {
    ptt.cancel();
  },
  onAbort() {
    client.sendAbort();
  },
  onReset() {
    client.sendReset();
  },
  onJob: (action, id, offset) => client.job(action, id, offset),
  onNavigationRequest: (request) => client.requestNavigation(request),
  onNavigationImage: image => glasses?.renderNavigationMap(image),
  async onSessions(action, id, offset) {
    if (action !== 'list' && ptt.active) throw new SessionControlError('busy');
    return client.manageSessions(action, id, offset);
  },
  onSettingsSave(url) {
    gatewayUrl = url;
    void store.save({ gatewayUrl: url });
    client.disconnect();
    client.configure({ url });
    client.connect();
    ui.toast(t.savedReconnecting);
  },
  onRepair() {
    client.disconnect();
    void store.clearAuth();
    ui.showPairScreen(gatewayUrl || defaultGatewayUrl());
    ui.setConn(t.connUnpaired, 'bad');
  },
});

const client = new LensClient({
  onState(state, detail) {
    const [text, kind] = CONN_TEXT[state];
    ui.setConn(detail ? `${text}（${detail}）` : text, kind);
    simulator?.onState(state);
  },
  onPlaces: items => ui.showPlaces(items, gatewayUrl),
  onJobs: available => ui.updateJobs(available),
  onNavigationAvailable(available) {
    if (!available) navigationTracker.stop();
    ui.setNavigationAvailable(available);
  },
  onNavigationTracking: (id, active) => navigationTracker.update(id, active),
  onNavigation: state => ui.showNavigation(state),
  onNavigationMap: map => ui.showNavigationMap(map),
  onNavigationChoices: choices => ui.showNavigationChoices(choices),
  onNavigationNotice: message => { if (message) ui.toast(message); },
  onSessionControls(available) {
    ui.setSessionControls(available);
  },
  onFrame(frame) {
    lastFrame = frame.containers;
    glasses?.renderFrame(frame.containers, frame.state === 'NAV');
    ui.setFrame(frame);
    if (frame.state !== lastFrameState && (frame.state === 'S4' || frame.state === 'S7' || frame.state === 'S8')) {
      ui.refreshSessions(frame.state === 'S4');
    }
    lastFrameState = frame.state;
  },
  onPaired({ deviceId, refreshToken }) {
    void store.save({ gatewayUrl, deviceId, refreshToken });
    ui.showMainScreen(gatewayUrl);
    ui.toast(t.pairOk);
  },
  onPairFailed(message) {
    ui.showPairScreen(gatewayUrl || defaultGatewayUrl());
    ui.showPairError(message);
  },
  onAuthLost() {
    void store.clearAuth();
    ui.showPairScreen(gatewayUrl || defaultGatewayUrl());
    ui.showPairError(t.pairExpired);
  },
  onConnectionLost() {
    // 本地看门狗：眼镜与手机预览同时盖掉旧帧，消灭"旧帧撒谎"
    const offline: FrameContainers = {
      status: WATCHDOG_STATUS,
      body: lastFrame?.body ?? '',
      foot: GLYPHS.disconnected + 'OFF',
    };
    lastFrame = offline;
    lastFrameState = 'offline';
    glasses?.renderFrame(offline);
    void glasses?.pushStatusNow(WATCHDOG_STATUS);
    ui.setPreview(offline);
    ui.setStatusLine(WATCHDOG_STATUS);
  },
  onServerError(code, message) {
    if (code === 'busy') ui.toast(message ?? t.busy);
    else ui.toast(message ?? t.serverError(code));
  },
  async onCmd(cmd) {
    // 协议 v1.1：目前只有 telemetry 一条。不认识的命令**抛错**，
    // 让网关收到 ok:false —— 假装成功会让它把空对象当成真实遥测。
    if (cmd === 'location') return glasses?.location() ?? null;
    if (cmd !== 'telemetry') throw new Error(`unsupported cmd: ${cmd}`);
    if (!glasses) throw new Error('no_bridge');
    return glasses.telemetry();
  },
});

const navigationTracker = new NavigationTracker(
  async (fix, denied) => {
    if (glasses) return glasses.watchNavigationLocation(fix);
    const geolocation = navigator.geolocation;
    if (!geolocation) return null;
    const watch = geolocation.watchPosition(position => {
      const { latitude, longitude, accuracy, heading, speed } = position.coords;
      fix({ latitude, longitude, accuracy, timestamp: position.timestamp,
        heading: heading ?? undefined, speed: speed ?? undefined });
    }, error => { if (error.code === error.PERMISSION_DENIED) denied(); }, {
      enableHighAccuracy: true, maximumAge: 0, timeout: 8000,
    });
    return () => geolocation.clearWatch(watch);
  },
  (id, fix) => client.sendNavigationFix(id, fix),
  (id, ok) => client.reportNavigationTracking(id, ok),
);

const ptt = new PttController({
  // 没有 bridge（不在 Even App 内跑）时按"开麦成功"处理：
  // 眼镜画面不可用不该顺带把手机上的说话按钮也废掉。
  audioControl: (open) => (glasses ? glasses.audioControl(open) : Promise.resolve(true)),
  sendStart: () => client.sendPttStart(),
  sendStop: () => client.sendPttStop(),
  sendCancel: () => client.sendPttCancel(),
  setUi: (active) => ui.setPttActive(active),
  toast: (msg) => ui.toast(msg),
});

/**
 * 镜腿 / R1 戒指手势 → 动作。
 *
 * 区分来源是有意的：以前 `eventSource` 从未被读取，戒指双击会直接退出插件。
 * 官方的"双击退出"是镜腿手势，戒指上把它映射成向前翻页更合理，也不会误退出。
 */
function handleGesture(g: InputGesture): void {
  switch (g.kind) {
    case 'tap':
      client.sendPage('next');
      break;
    case 'swipeDown':
      client.sendPage('next');
      break;
    case 'swipeUp':
      client.sendPage('prev');
      break;
    case 'doubleTap':
      if (g.source === 'ring') {
        client.sendPage('prev');
      } else {
        ptt.cancel();
        void glasses?.exit();   // 官方标准退出
      }
      break;
    case 'longPress':
      // 长按 = 按住说话，来源不设限（镜腿与戒指都认）。关键是**不能**把它误判成单击 ——
      // SDK 0.0.10 上长按会被降级成 CLICK，一次长按等于两次误翻页。
      ptt.start('gesture');
      break;
    case 'longPressRelease':
      // 松手事件同样走 BLE，丢一帧就永远不来 —— 兜底的是 PttController 里的看门狗。
      ptt.stop();
      break;
  }
}

function formatGlassesStatus(status: DeviceStatus): string {
  if (!status.isConnected()) return t.glassesOffline;
  const parts: string[] = [t.glassesOnline];   // 标注：文案表是 as const，否则数组会被推成字面量联合
  if (typeof status.batteryLevel === 'number') parts.push(t.battery(status.batteryLevel));
  if (status.isCharging) parts.push(t.charging);
  parts.push(status.isWearing ? t.worn : t.notWorn);
  return parts.join(' · ');
}

export function sendSimulatorText(text: string): boolean {
  return !ptt.active && client.sendSimulatorText(text);
}

export async function bootstrap(options?: SimulatorOptions): Promise<void> {
  simulator = options;
  if (options) client.enableSimulatorInput();
  // 1) UI 先行
  ui.mount();
  ui.setConn(t.connInit);
  ui.setGlassesStatus(t.glassesChecking);

  // 2) bridge 等待（3s 超时）
  const bridge = await connectBridge(3000);
  if (!bridge) {
    ui.setBridgeNotice(t.noHostNotice);
    ui.setGlassesStatus(t.glassesNoHost);
  } else {
    store.setBridge(bridge);
    glasses = new GlassesController(bridge, {
      onGesture: handleGesture,
      onForegroundExit() {
        // 前台交互层关闭，**页面仍挂载**：只暂停录音，绝不断开 WS。
        // 以前它和 SYSTEM_EXIT 走同一条 teardown，用户瞥一眼别的再回来连接就永久丢了。
        ptt.cancel();
      },
      onForegroundEnter() {
        // 回到前台：overlay 可能盖过画面，重绘最近一帧
        if (lastFrame) glasses?.renderFrame(lastFrame, lastFrameState === 'NAV');
      },
      onExit() {
        ptt.cancel();
        client.requestNavigation({ action: 'stop' });
        navigationTracker.stop();
        client.disconnect();
      },
      onAudioPcm(pcm) {
        if (ptt.active) client.sendPcm(pcm);
      },
      onDeviceStatus(status) {
        ui.setGlassesStatus(formatGlassesStatus(status));
      },
      onTelemetry(telemetry) {
        // 设备真的报了状态变化 ⇒ 主动上报。这是网关唯一"新鲜"的遥测来源；
        // 网关那边的 poll 只能拿到手机可能缓存的值（见 device/telemetry.py）。
        client.sendTelemetry(telemetry);
      },
    });

    // 3) 容器创建；失败（非 0）时手机页显示错误
    const result = await glasses.createContainers();
    if (result !== 0) {
      ui.setBridgeNotice(t.hudInitFailed(result));
    }
  }

  if (simulator?.url) {
    gatewayUrl = simulator.url;
    ui.showMainScreen(gatewayUrl, true);
    client.configure({ url: gatewayUrl, simulator: true });
    client.connect();
    return;
  }

  // 4) 读配置，决定进配对屏还是直接连接
  const cfg = await store.load();
  gatewayUrl = cfg.gatewayUrl || defaultGatewayUrl();
  if (cfg.gatewayUrl && cfg.refreshToken) {
    ui.showMainScreen(gatewayUrl);
    client.configure({ url: cfg.gatewayUrl, refreshToken: cfg.refreshToken });
    client.connect();
  } else {
    ui.showPairScreen(gatewayUrl);
    ui.setConn(t.connUnpaired, 'bad');
  }
}

window.addEventListener('beforeunload', () => {
  ptt.cancel();
  navigationTracker.stop();
});
