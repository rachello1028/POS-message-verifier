// ISO 8583 欄位說明（給「自訂回應欄位」下拉選單用）
// 欄位清單、格式、長度與 host_simulator.py 的 FIELD_DEFS 一致；
// 模擬後台只會組 FIELD_DEFS 裡有的欄位，所以這裡不列其他欄位。

export interface IsoFieldInfo {
  id: number;
  /** 子欄位用的覆蓋 key（例：'56.TN'），沒有就是整個欄位 String(id) */
  key?: string;
  /** 最短長度（變動長度欄位用） */
  minLen?: number;
  zh: string;        // 中文名稱
  en: string;        // 英文名稱
  type: 'n' | 'an' | 'ans' | 'b' | 'z';
  lenType: 'FIXED' | 'LLVAR' | 'LLLVAR';
  len: number;       // FIXED = 實際長度；VAR = 最大長度
  hint?: string;     // 填寫提示
  common?: boolean;  // 常用來覆寫的回應欄位，排在選單最前面
}

export const ISO_FIELDS: IsoFieldInfo[] = [
  { id: 2,  zh: '卡號', en: 'Primary Account Number', type: 'n', lenType: 'LLVAR', len: 19 },
  { id: 3,  zh: '處理碼', en: 'Processing Code', type: 'n', lenType: 'FIXED', len: 6, hint: '例：000000 銷售、200000 退貨' },
  { id: 4,  zh: '交易金額', en: 'Amount, Transaction', type: 'n', lenType: 'FIXED', len: 12, hint: '含 2 位小數不含小數點，例：100 元 = 000000010000', common: true },
  { id: 5,  zh: '清算金額', en: 'Amount, Settlement', type: 'n', lenType: 'FIXED', len: 12 },
  { id: 6,  zh: '持卡人帳單金額', en: 'Amount, Cardholder Billing', type: 'n', lenType: 'FIXED', len: 12 },
  { id: 7,  zh: '傳送日期時間', en: 'Transmission Date & Time', type: 'n', lenType: 'FIXED', len: 10, hint: 'MMDDhhmmss' },
  { id: 8,  zh: '持卡人帳單手續費', en: 'Amount, Cardholder Billing Fee', type: 'n', lenType: 'FIXED', len: 8 },
  { id: 9,  zh: '清算匯率', en: 'Conversion Rate, Settlement', type: 'n', lenType: 'FIXED', len: 8 },
  { id: 10, zh: '持卡人帳單匯率', en: 'Conversion Rate, Cardholder Billing', type: 'n', lenType: 'FIXED', len: 8 },
  { id: 11, zh: '系統追蹤號 STAN', en: 'System Trace Audit Number', type: 'n', lenType: 'FIXED', len: 6 },
  { id: 12, zh: '交易時間', en: 'Time, Local Transaction', type: 'n', lenType: 'FIXED', len: 6, hint: 'hhmmss', common: true },
  { id: 13, zh: '交易日期', en: 'Date, Local Transaction', type: 'n', lenType: 'FIXED', len: 4, hint: 'MMDD', common: true },
  { id: 14, zh: '卡片有效期', en: 'Date, Expiration', type: 'n', lenType: 'FIXED', len: 4, hint: 'YYMM' },
  { id: 15, zh: '清算日期', en: 'Date, Settlement', type: 'n', lenType: 'FIXED', len: 4, hint: 'MMDD' },
  { id: 16, zh: '轉換日期', en: 'Date, Conversion', type: 'n', lenType: 'FIXED', len: 4, hint: 'MMDD' },
  { id: 22, zh: '輸入模式', en: 'Point of Service Entry Mode', type: 'n', lenType: 'FIXED', len: 4 },
  { id: 23, zh: '卡片序號', en: 'Card Sequence Number', type: 'n', lenType: 'FIXED', len: 3 },
  { id: 24, zh: 'NII', en: 'Network International Identifier', type: 'n', lenType: 'FIXED', len: 3 },
  { id: 25, zh: 'POS 條件碼', en: 'Point of Service Condition Code', type: 'n', lenType: 'FIXED', len: 2 },
  { id: 26, zh: 'POS 擷取碼', en: 'Point of Service Capture Code', type: 'n', lenType: 'FIXED', len: 2 },
  { id: 27, zh: '授權碼長度', en: 'Authorization ID Response Length', type: 'n', lenType: 'FIXED', len: 2 },
  { id: 28, zh: '交易手續費', en: 'Amount, Transaction Fee', type: 'an', lenType: 'FIXED', len: 9 },
  { id: 32, zh: '收單機構代碼', en: 'Acquiring Institution ID', type: 'n', lenType: 'LLVAR', len: 11 },
  { id: 35, zh: '磁軌二資料', en: 'Track II Data', type: 'z', lenType: 'LLVAR', len: 37 },
  { id: 37, zh: '調閱編號 RRN', en: 'Retrieval Reference Number', type: 'an', lenType: 'FIXED', len: 12, common: true },
  { id: 38, zh: '授權碼', en: 'Authorization Identification Response', type: 'an', lenType: 'FIXED', len: 6, hint: '英數 6 碼，不足右補空白', common: true },
  { id: 39, zh: '回應碼', en: 'Response Code', type: 'an', lenType: 'FIXED', len: 2, hint: '00 核准、05 拒絕、51 餘額不足、54 卡片過期…', common: true },
  { id: 41, zh: '端末機代號 TID', en: 'Card Acceptor Terminal ID', type: 'ans', lenType: 'FIXED', len: 8 },
  { id: 42, zh: '特店代號 MID', en: 'Card Acceptor ID Code', type: 'ans', lenType: 'FIXED', len: 15 },
  { id: 43, zh: '特店名稱/地點', en: 'Card Acceptor Name/Location', type: 'ans', lenType: 'FIXED', len: 40 },
  { id: 44, zh: '附加回應資料', en: 'Additional Response Data', type: 'an', lenType: 'LLVAR', len: 25, common: true },
  { id: 45, zh: '磁軌一資料', en: 'Track I Data', type: 'an', lenType: 'LLVAR', len: 76 },
  { id: 47, zh: '附加資料（國內）', en: 'Additional Data National', type: 'ans', lenType: 'LLLVAR', len: 999, hint: '彰銀聚合支付：訂單編號（Order Number）' },
  { id: 48, zh: '附加私有資料', en: 'Additional Private Data', type: 'ans', lenType: 'LLLVAR', len: 999, common: true },
  { id: 49, zh: '交易幣別', en: 'Currency Code, Transaction', type: 'n', lenType: 'FIXED', len: 3, hint: '901 = 新台幣' },
  { id: 50, zh: '清算幣別', en: 'Currency Code, Settlement', type: 'n', lenType: 'FIXED', len: 3 },
  { id: 51, zh: '帳單幣別', en: 'Currency Code, Billing', type: 'n', lenType: 'FIXED', len: 3 },
  { id: 52, zh: 'PIN Block', en: 'PIN Block', type: 'b', lenType: 'FIXED', len: 8 },
  { id: 54, zh: '附加金額', en: 'Additional Amounts', type: 'an', lenType: 'LLLVAR', len: 120, common: true },
  { id: 55, zh: 'EMV / ICC 資料', en: 'ICC/EMV Data', type: 'b', lenType: 'LLLVAR', len: 999, hint: 'TLV 的 hex 字串，例：910A…（Issuer Authentication Data）', common: true },
  { id: 56, key: '56.TN', zh: '綠界授權單號（TN）', en: 'ECPay Order number', type: 'ans', lenType: 'LLVAR', len: 20, minLen: 1, hint: '只填單號本身，F56 其他 tag 保留、長度碼自動算；僅綠界ECPay', common: true },
  { id: 56, zh: '保留（私有）', en: 'Reserved Private', type: 'ans', lenType: 'LLLVAR', len: 999 },
  { id: 57, zh: '保留（國家）', en: 'Reserved National', type: 'ans', lenType: 'LLLVAR', len: 999 },
  { id: 58, zh: '保留（國家）', en: 'Reserved National', type: 'ans', lenType: 'LLLVAR', len: 999 },
  { id: 59, zh: '保留（私有）', en: 'Reserved Private', type: 'ans', lenType: 'LLLVAR', len: 999, hint: '各收單行自訂（例：GP SmartPay 的 TAG）' },
  { id: 60, zh: '保留（私有）', en: 'Reserved Private', type: 'ans', lenType: 'LLLVAR', len: 999, hint: '各收單行自訂（常放批次號）' },
  { id: 61, zh: '保留（私有）', en: 'Reserved Private', type: 'ans', lenType: 'LLLVAR', len: 999 },
  { id: 62, zh: '保留（私有）', en: 'Reserved Private', type: 'ans', lenType: 'LLLVAR', len: 999, hint: '各收單行自訂（常放調閱編號/發票號）' },
  { id: 63, zh: '保留（私有）', en: 'Reserved Private', type: 'ans', lenType: 'LLLVAR', len: 999, hint: '各收單行自訂（結帳常放筆數/金額）' },
  { id: 64, zh: 'MAC', en: 'MAC', type: 'b', lenType: 'FIXED', len: 8 },
  { id: 70, zh: '網路管理資訊碼', en: 'Network Management Information Code', type: 'n', lenType: 'FIXED', len: 3 },
  { id: 90, zh: '原始交易資料', en: 'Original Data Elements', type: 'n', lenType: 'FIXED', len: 42 },
  { id: 95, zh: '替代金額', en: 'Replacement Amounts', type: 'an', lenType: 'FIXED', len: 42 },
  { id: 100, zh: '接收機構代碼', en: 'Receiving Institution ID', type: 'n', lenType: 'LLVAR', len: 11 },
  { id: 128, zh: 'MAC 2', en: 'MAC 2', type: 'b', lenType: 'FIXED', len: 8 },
];

export const isoFieldKey = (f: IsoFieldInfo) => f.key ?? String(f.id);

const BY_KEY = new Map(ISO_FIELDS.map(f => [isoFieldKey(f), f]));

export function getIsoField(fid: string): IsoFieldInfo | undefined {
  return BY_KEY.get(fid.trim().replace(/^F/i, '').toUpperCase());
}

/** 格式說明，例：an 6 碼（固定）、ans LLLVAR 最長 999 */
export function describeIsoFormat(f: IsoFieldInfo): string {
  const typeLabel: Record<IsoFieldInfo['type'], string> = {
    n: '數字', an: '英數', ans: '英數+符號', b: 'Binary（填 hex）', z: '磁軌',
  };
  const lenLabel = f.key
    ? `F56 子欄位 ${f.minLen ?? 1}~${f.len} 碼`
    : f.lenType === 'FIXED' ? `固定 ${f.len} 碼` : `${f.lenType} 最長 ${f.len}`;
  return `${typeLabel[f.type]}・${lenLabel}`;
}

/** 輸入值檢查，回傳警告文字（沒問題回傳 null） */
export function checkIsoValue(f: IsoFieldInfo, val: string): string | null {
  const v = val.trim();
  if (!v) return null;
  if (f.type === 'n' && !/^\d+$/.test(v)) return '這欄是數字格式，只能填 0-9';
  if (f.type === 'b' && (!/^[0-9a-fA-F]*$/.test(v) || v.length % 2)) return 'Binary 欄位要填偶數長度的 hex 字串';
  const realLen = f.type === 'b' ? v.length / 2 : v.length;
  if (f.lenType === 'FIXED' && realLen > f.len) return `超過 ${f.len} 碼，會被截斷`;
  if (f.lenType !== 'FIXED' && realLen > f.len) return `超過最長 ${f.len}`;
  if (f.minLen && realLen < f.minLen) return `至少 ${f.minLen} 碼`;
  return null;
}
