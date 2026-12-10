import type { AllRules, ConnectionStatus, TransactionResult, TransactionStep, StepResult } from '../types';
import { parseIsoLog, verifyMessage } from './isoVerifier';

const DEFAULT_BRIDGE_URL = 'ws://127.0.0.1:9999';

export interface BridgeCallbacks {
  onStatus: (status: ConnectionStatus, msg?: string) => void;
  onDevices: (devices: string[]) => void;
  onRules: (rules: AllRules) => void;
  onRulesSaved: () => void;
  onTransaction: (tx: TransactionResult) => void;
  onError: (msg: string) => void;
  onLogcatExited?: () => void;
}

const HEARTBEAT_INTERVAL_MS = 25_000;  // 每 25 秒送一次 ping
const HEARTBEAT_TIMEOUT_MS  = 10_000;  // 等不到 pong 就強制重連
const RECONNECT_DELAY_MS    =  3_000;

export class AdbBridge {
  private ws: WebSocket | null = null;
  private url: string;
  private callbacks: BridgeCallbacks;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private heartbeatTimer: ReturnType<typeof setInterval> | null = null;
  private pongTimer: ReturnType<typeof setTimeout> | null = null;
  private connectTimer: ReturnType<typeof setTimeout> | null = null;
  private autoProbeTimer: ReturnType<typeof setInterval> | null = null;
  private cancelled = false;
  private reconnectCount = 0;
  private static readonly MAX_RECONNECTS = 3;
  private static readonly CONNECT_TIMEOUT_MS = 8_000;
  private static readonly AUTO_PROBE_MS = 5_000;

  // 多段式交易狀態
  private pendingSteps: TransactionStep[] = [];
  private currentStepIdx = 0;
  private accumulatedStepResults: StepResult[] = [];
  private txCounter = 0;
  private currentBank = '';
  private currentTransType = '';

  // Log 緩衝（收集一段完整電文 REQ+RSP）
  private logBuffer: string[] = [];
  private isCapturing = false;
  private monitoringDevice: string | null = null;
  private stepTimeoutTimer: ReturnType<typeof setTimeout> | null = null;
  private static readonly STEP_TIMEOUT_MS = 15_000;

  constructor(callbacks: BridgeCallbacks, url?: string) {
    this.callbacks = callbacks;
    this.url = url ?? DEFAULT_BRIDGE_URL;
  }

  connect(probe = false): void {
    if (this.ws?.readyState === WebSocket.OPEN) return;
    this.cancelled = false;
    this.clearReconnect();
    this.reconnectCount = 0;
    this.openSocket(probe);
    this.startAutoProbe();
  }

  /**
   * 沒連上時每 5 秒在背景偷偷試一次（失敗不改畫面狀態），
   * Bridge 晚一步才開、或重連次數用完之後，開好就會自動接上。按「取消」後停止。
   */
  private startAutoProbe(): void {
    if (this.autoProbeTimer) return;
    this.autoProbeTimer = setInterval(() => {
      if (this.cancelled || this.ws || this.reconnectTimer) return;
      this.openSocket(true, true);
    }, AdbBridge.AUTO_PROBE_MS);
  }

  private stopAutoProbe(): void {
    if (this.autoProbeTimer) { clearInterval(this.autoProbeTimer); this.autoProbeTimer = null; }
  }

  /**
   * 建立一條 WebSocket。
   * probe：頁面載入時的靜默探測，失敗只回 disconnected、不自動重連。
   * 握手超過 CONNECT_TIMEOUT_MS 沒結果就主動放棄，避免永遠卡在「連線中」。
   */
  private openSocket(probe: boolean, silent = false): void {
    this.detachSocket();
    if (!probe) this.callbacks.onStatus('connecting');
    const reportProbeFail = () => { if (!silent) this.callbacks.onStatus('disconnected'); };

    let ws: WebSocket;
    try {
      ws = new WebSocket(this.url);
    } catch (err) {
      if (probe) reportProbeFail(); else this.callbacks.onStatus('error', String(err));
      return;
    }
    this.ws = ws;
    let failed = false;
    let opened = false;

    this.connectTimer = setTimeout(() => {
      this.connectTimer = null;
      if (this.ws !== ws || ws.readyState !== WebSocket.CONNECTING) return;
      failed = true;
      this.detachSocket();
      if (probe) {
        reportProbeFail();
      } else {
        this.callbacks.onStatus('error', `連線逾時（${AdbBridge.CONNECT_TIMEOUT_MS / 1000} 秒），請確認 ADB Bridge 已啟動、Port 正確`);
      }
    }, AdbBridge.CONNECT_TIMEOUT_MS);

    ws.onopen = () => {
      if (this.ws !== ws) return;
      this.clearConnectTimer();
      opened = true;
      this.reconnectCount = 0;
      this.callbacks.onStatus('connected', 'ADB Bridge 連線成功');
      this.startHeartbeat();
    };

    ws.onerror = () => {
      if (this.ws !== ws) return;
      failed = true;
      // onclose 會緊接著觸發，由 onclose 決定要不要重連
    };

    ws.onclose = () => {
      if (this.ws !== ws) return;   // 已被取消／換掉的舊連線，不准再動狀態
      this.clearConnectTimer();
      this.stopHeartbeat();
      this.ws = null;
      if (this.monitoringDevice !== null) {
        this.monitoringDevice = null;
        this.callbacks.onLogcatExited?.();
      }
      if (probe && !opened) {   // 探測沒連上：安靜結束；連上後才斷的要照一般斷線處理
        reportProbeFail();
        return;
      }
      this.callbacks.onStatus(
        failed ? 'error' : 'disconnected',
        failed ? '無法連線至 ADB Bridge（請確認 adb_bridge.py 已執行）' : '連線已中斷',
      );
      this.scheduleReconnect();
    };

    ws.onmessage = (e) => { if (this.ws === ws) this.handleMessage(e); };
  }

  /** 拔掉目前 socket 的事件並關閉，之後它的 onclose 不會再觸發重連 */
  private detachSocket(): void {
    this.clearConnectTimer();
    this.stopHeartbeat();
    const ws = this.ws;
    this.ws = null;
    if (ws) {
      ws.onopen = ws.onclose = ws.onerror = ws.onmessage = null;
      try { ws.close(); } catch { /* ignore */ }
    }
  }

  private clearConnectTimer(): void {
    if (this.connectTimer) { clearTimeout(this.connectTimer); this.connectTimer = null; }
  }

  private clearReconnect(): void {
    if (this.reconnectTimer) { clearTimeout(this.reconnectTimer); this.reconnectTimer = null; }
  }

  /** 元件卸載／換 port 時用：安靜地斷開，不回報狀態、不重連 */
  disconnect(): void {
    this.stopAutoProbe();
    this.clearReconnect();
    this.detachSocket();
  }

  /** 使用者按「取消」：停止連線與自動重連 */
  cancel(): void {
    this.cancelled = true;
    this.clearReconnect();
    this.detachSocket();
    if (this.monitoringDevice !== null) {
      this.monitoringDevice = null;
      this.callbacks.onLogcatExited?.();
    }
    this.callbacks.onStatus('disconnected', '已取消連線');
  }

  private scheduleReconnect(): void {
    this.clearReconnect();
    this.reconnectCount++;
    if (this.reconnectCount > AdbBridge.MAX_RECONNECTS) {
      this.callbacks.onStatus('error', `重連失敗 ${AdbBridge.MAX_RECONNECTS} 次，已停止自動重連`);
      return;
    }
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.openSocket(false);
    }, RECONNECT_DELAY_MS);
  }

  // ── 心跳 (防殭屍連線) ───────────────────────────────────────────────────────

  private startHeartbeat(): void {
    this.stopHeartbeat();
    this.heartbeatTimer = setInterval(() => {
      if (this.ws?.readyState !== WebSocket.OPEN) {
        this.stopHeartbeat();
        return;
      }
      // 送出 JSON ping
      this.ws.send(JSON.stringify({ command: 'ping' }));
      // 若 10 秒內沒收到 pong → 視為殭屍連線，強制關閉重連
      this.pongTimer = setTimeout(() => {
        console.warn('[Bridge] Heartbeat timeout — 強制重連');
        this.ws?.close();
      }, HEARTBEAT_TIMEOUT_MS);
    }, HEARTBEAT_INTERVAL_MS);
  }

  private stopHeartbeat(): void {
    if (this.heartbeatTimer) { clearInterval(this.heartbeatTimer); this.heartbeatTimer = null; }
    if (this.pongTimer)      { clearTimeout(this.pongTimer);       this.pongTimer = null; }
  }

  private send(data: object): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(data));
    }
  }

  // ── 公開命令 ────────────────────────────────────────────────────────────────

  refreshDevices(): void {
    this.send({ command: 'get_devices' });
  }

  startLogcat(device: string): void {
    this.monitoringDevice = device;
    this.send({ command: 'start_logcat', device });
  }

  stopLogcat(): void {
    this.monitoringDevice = null;
    this.send({ command: 'stop_logcat' });
  }

  saveRules(rules: AllRules): void {
    this.send({ command: 'save_rules', data: rules });
  }

  setTxCounter(n: number): void {
    this.txCounter = n;
  }

  /** 設定要監測的交易（告知 bridge 當前銀行/交易種類及步驟） */
  setTestTarget(bank: string, transType: string, steps: TransactionStep[]): void {
    this.currentBank = bank;
    this.currentTransType = transType;
    this.pendingSteps = steps;
    this.currentStepIdx = 0;
    this.accumulatedStepResults = [];
    this.logBuffer = [];
    this.isCapturing = false;
    this.clearStepTimeout();
  }

  resetTransaction(): void {
    this.currentStepIdx = 0;
    this.accumulatedStepResults = [];
    this.logBuffer = [];
    this.clearStepTimeout();
    this.isCapturing = false;
  }

  // ── 訊息處理 ────────────────────────────────────────────────────────────────

  private handleMessage(e: MessageEvent): void {
    try {
      const data = JSON.parse(e.data as string);

      switch (data.type) {
        case 'status':
          this.callbacks.onStatus(data.status as ConnectionStatus, data.message as string);
          break;
        case 'devices':
          this.callbacks.onDevices(data.data as string[]);
          break;
        case 'rules':
          this.callbacks.onRules(data.data as AllRules);
          break;
        case 'rules_saved':
          this.callbacks.onRulesSaved();
          break;
        case 'pong':
          // 收到 pong：清除 pongTimer，心跳正常
          if (this.pongTimer) { clearTimeout(this.pongTimer); this.pongTimer = null; }
          break;
        case 'logcat_started':
          console.log('[Bridge] Logcat started on device:', data.device);
          break;
        case 'logcat_stopped':
          console.log('[Bridge] Logcat stopped');
          break;
        case 'logcat_exited':
          console.warn('[Bridge] Logcat process exited unexpectedly');
          this.callbacks.onLogcatExited?.();
          break;
        case 'logcat':
          this.processLogLine(data.message as string);
          break;
        case 'error':
          this.callbacks.onError(data.message as string);
          break;
      }
    } catch {
      // 非 JSON 訊息，忽略
    }
  }

  /**
   * 逐行處理 logcat
   * 對齊原始 Python 邏輯：一個 buffer 從 REAL SEND DATA Pack START
   * 一直收集到 RECEIVE DATA UnPack END 才 flush，包含 REQ+RSP 兩個區塊
   */
  private processLogLine(line: string): void {
    if (line.includes('REAL SEND DATA Pack START')) {
      if (this.isCapturing) {
        console.warn('[LogCapture] 前一筆 buffer 尚未 flush 就開始新區塊，強制 flush');
        const rawLog = this.logBuffer.join('\n');
        const parsed = parseIsoLog(rawLog);
        this.logBuffer = [];
        this.evaluateBuffer(parsed, rawLog);
      }
      this.isCapturing = true;
      this.logBuffer = [line];
      return;
    }

    if (this.isCapturing) {
      this.logBuffer.push(line);

      if (line.includes('RECEIVE DATA UnPack END')) {
        this.isCapturing = false;
        const rawLog = this.logBuffer.join('\n');
        const parsed = parseIsoLog(rawLog);
        this.logBuffer = [];
        console.log('[LogCapture] flush buffer, parsed keys:', Object.keys(parsed).length,
          'MTI:', parsed['REQ_.MTI'] ?? '(none)',
          'pendingSteps:', this.pendingSteps.length,
          'stepIdx:', this.currentStepIdx);
        this.evaluateBuffer(parsed, rawLog);
      }
    }
  }

  private evaluateBuffer(parsed: Record<string, string>, rawLog?: string): void {
    if (this.pendingSteps.length === 0) {
      console.warn('[evaluateBuffer] pendingSteps 為空，跳過');
      return;
    }
    const actualMti = (parsed['REQ_.MTI'] ?? '').replace('0x', '').trim();
    const expectedStep = this.pendingSteps[this.currentStepIdx];
    const expectedMti = expectedStep.mti.trim();
    console.log('[evaluateBuffer] actualMTI:', actualMti, 'expectedMTI:', expectedMti,
      'stepIdx:', this.currentStepIdx, '/', this.pendingSteps.length);

    // MTI 不符合這一步
    if (actualMti && !actualMti.includes(expectedMti)) {
      // 檢查是否是新的一筆交易開始（MTI 符合第一步驟）
      const firstStepMti = this.pendingSteps[0].mti.trim();
      if (actualMti.includes(firstStepMti)) {
        if (this.accumulatedStepResults.length > 0) {
          this.emitTransaction(false);
        } else {
          this.currentStepIdx = 0;
          this.accumulatedStepResults = [];
        }
        // 遞迴呼叫自己來處理這筆新交易
        this.evaluateBuffer(parsed, rawLog);
        return;
      }
      return;
    }

    const { pass, results } = verifyMessage(parsed, expectedStep.fields);

    const pan = parsed['REQ_2'] ?? parsed['2'] ?? '';
    const rawEntryMode = parsed['REQ_62_TAG_01'] ?? parsed['REQ_62_01'] ?? parsed['REQ_22'] ?? parsed['22'] ?? '';
    const rawCardType = parsed['REQ_62_TAG_02'] ?? parsed['REQ_62_02'] ?? '';
    const stepResult: StepResult = {
      stepName: expectedStep.step_name,
      mti: actualMti || expectedMti,
      pass,
      fields: results,
      auth: parsed['RSP_38'] ?? parsed['38'] ?? '—',
      rrn: parsed['RSP_37'] ?? parsed['37'] ?? '—',
      trace: this.extractTrace(parsed),
      pcode: parsed['REQ_3'] ?? parsed['3'] ?? '',
      entryMode: this.normalizeEntryMode(this.parseHexLabel(rawEntryMode)),
      cardBrand: rawCardType
        ? this.mapCardType(this.parseHexLabel(rawCardType))
        : this.detectCardBrand(pan, this.currentTransType),
      rawLog: rawLog ?? '',
    };

    this.accumulatedStepResults.push(stepResult);
    this.currentStepIdx++;
    this.clearStepTimeout();

    // 所有步驟都完成
    if (this.currentStepIdx >= this.pendingSteps.length) {
      this.emitTransaction(true);
    } else {
      // 還有步驟未完成，啟動超時計時器
      this.stepTimeoutTimer = setTimeout(() => {
        console.warn(`[TIMEOUT] 第 ${this.currentStepIdx + 1} 步超時未到，輸出已完成的 ${this.accumulatedStepResults.length} 步`);
        this.emitTransaction(false);
      }, AdbBridge.STEP_TIMEOUT_MS);
    }
  }

  private emitTransaction(allStepsComplete: boolean): void {
    this.clearStepTimeout();
    if (this.accumulatedStepResults.length === 0) return;

    this.txCounter++;
    const allPass = allStepsComplete && this.accumulatedStepResults.every(s => s.pass);

    const tx: TransactionResult = {
      id: this.txCounter,
      timestamp: new Date().toLocaleTimeString('zh-TW'),
      bank: this.currentBank,
      transactionType: this.currentTransType,
      pass: allPass,
      steps: [...this.accumulatedStepResults],
      incomplete: !allStepsComplete,
    };

    this.callbacks.onTransaction(tx);

    this.currentStepIdx = 0;
    this.accumulatedStepResults = [];
  }

  private clearStepTimeout(): void {
    if (this.stepTimeoutTimer) {
      clearTimeout(this.stepTimeoutTimer);
      this.stepTimeoutTimer = null;
    }
  }

  private parseHexLabel(raw: string): string {
    const m = raw.match(/\(([^)]+)\)/);
    return m ? m[1] : raw;
  }

  private normalizeEntryMode(raw: string): string {
    if (/^[A-Z]$/i.test(raw)) return raw;
    const digits = raw.replace(/\D/g, '');
    if (digits.length >= 3) {
      const panMode = digits.substring(digits.length - 3, digits.length - 1);
      const modeMap: Record<string, string> = {
        '01': 'M', '02': 'S', '05': 'C', '07': 'W',
        '51': 'W', '80': 'F', '90': 'S', '91': 'W',
      };
      if (modeMap[panMode]) return modeMap[panMode];
    }
    return raw;
  }

  private mapCardType(code: string): string {
    const map: Record<string, string> = {
      V: 'V', M: 'M', J: 'J', A: 'AMEX',
      U: 'CUP', D: 'Discover', N: 'NCC',
    };
    return map[code] ?? code;
  }

  private detectCardBrand(pan: string, transType?: string): string {
    if (transType) {
      if (/smartpay/i.test(transType)) return 'SP';
      if (/銀聯/.test(transType)) return 'CUP';
    }
    const p = pan.replace(/\s/g, '');
    if (!p || p.length < 4) return '';
    if (p.startsWith('4')) return 'V';
    const two = parseInt(p.substring(0, 2), 10);
    if (two >= 51 && two <= 55) return 'M';
    const four = parseInt(p.substring(0, 4), 10);
    if (four >= 2221 && four <= 2720) return 'M';
    if (p.startsWith('35')) return 'J';
    if (p.startsWith('34') || p.startsWith('37')) return 'AMEX';
    if (p.startsWith('62') || p.startsWith('81')) return 'CUP';
    return '';
  }

  private extractTrace(parsed: Record<string, string>): string {
    const tagKey = Object.keys(parsed).find(k =>
      /^REQ_62_TAG_04\b/.test(k) || /^REQ_62_04\b/.test(k)
    );
    if (tagKey) {
      const raw = parsed[tagKey];
      const m = raw.match(/\(([^)]+)\)/);
      if (m) return m[1];
      return raw;
    }
    const f11 = parsed['REQ_11'] ?? parsed['11'];
    if (f11) return f11;
    return '—';
  }
}
