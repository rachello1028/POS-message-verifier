#!/usr/bin/env python3
"""
POS Host Simulator — 模擬銀行後台
接收 POS 端末機 ISO 8583 電文，依規格自動生成回應。

使用方式:
    pip install websockets
    python host_simulator.py                    # 預設 TCP 8000 / WS 8001
    python host_simulator.py --port 8000        # 自訂 TCP port
    python host_simulator.py --ws-port 8001     # 自訂 WebSocket port
    python host_simulator.py --response-code 05 # 預設回應碼改為拒絕
"""

import asyncio
import ipaddress
import json
import os
import re
import socket
import ssl
import struct
import random
import string
import argparse
import traceback
from datetime import datetime, timezone
from pathlib import Path

try:
    import websockets
except ImportError:
    websockets = None

# WS 監控埠只接受這些網頁連進來（瀏覽器一定會帶 Origin）；None＝沒帶 Origin 的本機程式。
# 用預覽網址或其他 port 時，用環境變數 BRIDGE_ALLOWED_ORIGINS 追加（逗號分隔）。
ALLOWED_ORIGINS = [
    "https://pos-message-verifier.vercel.app",
    "https://ecr-transaction-master.vercel.app",
    "http://localhost:3001", "http://127.0.0.1:3001",
    "http://localhost:3000", "http://127.0.0.1:3000",
    None,
] + [o.strip() for o in os.environ.get("BRIDGE_ALLOWED_ORIGINS", "").split(",") if o.strip()]


# ═══════════════════════════════════════════════════════════════════════════════
#  ISO 8583 欄位定義表
# ═══════════════════════════════════════════════════════════════════════════════
#  格式: field_number: (data_type, length_type, max_length, name)
#    data_type:   'n' = numeric(BCD), 'an' = alphanumeric(ASCII),
#                 'ans' = alpha+special(ASCII), 'b' = binary, 'z' = track
#    length_type: 'FIXED' / 'LLVAR' / 'LLLVAR'
#    max_length:  最大長度（FIXED = 實際長度）

FIELD_DEFS = {
    2:  ('n',   'LLVAR',  19, 'Primary Account Number'),
    3:  ('n',   'FIXED',   6, 'Processing Code'),
    4:  ('n',   'FIXED',  12, 'Amount, Transaction'),
    5:  ('n',   'FIXED',  12, 'Amount, Settlement'),
    6:  ('n',   'FIXED',  12, 'Amount, Cardholder Billing'),
    7:  ('n',   'FIXED',  10, 'Transmission Date & Time'),
    8:  ('n',   'FIXED',   8, 'Amount, Cardholder Billing Fee'),
    9:  ('n',   'FIXED',   8, 'Conversion Rate, Settlement'),
    10: ('n',   'FIXED',   8, 'Conversion Rate, Cardholder Billing'),
    11: ('n',   'FIXED',   6, 'System Trace Audit Number'),
    12: ('n',   'FIXED',   6, 'Time, Local Transaction'),
    13: ('n',   'FIXED',   4, 'Date, Local Transaction'),
    14: ('n',   'FIXED',   4, 'Date, Expiration'),
    15: ('n',   'FIXED',   4, 'Date, Settlement'),
    16: ('n',   'FIXED',   4, 'Date, Conversion'),
    22: ('n',   'FIXED',   4, 'Point of Service Entry Mode'),
    23: ('n',   'FIXED',   3, 'Card Sequence Number'),
    24: ('n',   'FIXED',   3, 'Network International Identifier'),
    25: ('n',   'FIXED',   2, 'Point of Service Condition Code'),
    26: ('n',   'FIXED',   2, 'Point of Service Capture Code'),
    27: ('n',   'FIXED',   2, 'Authorization ID Response Length'),
    28: ('an',  'FIXED',   9, 'Amount, Transaction Fee'),
    32: ('n',   'LLVAR',  11, 'Acquiring Institution ID'),
    35: ('z',   'LLVAR',  37, 'Track II Data'),
    37: ('an',  'FIXED',  12, 'Retrieval Reference Number'),
    38: ('an',  'FIXED',   6, 'Authorization Identification Response'),
    39: ('an',  'FIXED',   2, 'Response Code'),
    41: ('ans', 'FIXED',   8, 'Card Acceptor Terminal ID'),
    42: ('ans', 'FIXED',  15, 'Card Acceptor ID Code'),
    43: ('ans', 'FIXED',  40, 'Card Acceptor Name/Location'),
    44: ('an',  'LLVAR',  25, 'Additional Response Data'),
    45: ('an',  'LLVAR',  76, 'Track I Data'),
    47: ('ans', 'LLLVAR', 999, 'Additional Data National'),  # 彰銀聚合支付：Order Number
    48: ('ans', 'LLLVAR', 999, 'Additional Private Data'),
    49: ('n',   'FIXED',   3, 'Currency Code, Transaction'),
    50: ('n',   'FIXED',   3, 'Currency Code, Settlement'),
    51: ('n',   'FIXED',   3, 'Currency Code, Billing'),
    52: ('b',   'FIXED',   8, 'PIN Block'),  # 8 bytes binary
    54: ('an',  'LLLVAR', 120, 'Additional Amounts'),
    55: ('b',   'LLLVAR', 999, 'ICC/EMV Data'),
    56: ('ans', 'LLLVAR', 999, 'Reserved Private'),
    57: ('ans', 'LLLVAR', 999, 'Reserved National'),
    58: ('ans', 'LLLVAR', 999, 'Reserved National'),
    59: ('ans', 'LLLVAR', 999, 'Reserved Private'),
    60: ('ans', 'LLLVAR', 999, 'Reserved Private'),
    61: ('ans', 'LLLVAR', 999, 'Reserved Private'),
    62: ('ans', 'LLLVAR', 999, 'Reserved Private'),
    63: ('ans', 'LLLVAR', 999, 'Reserved Private'),
    64: ('b',   'FIXED',   8, 'MAC'),
    70: ('n',   'FIXED',   3, 'Network Management Information Code'),
    90: ('n',   'FIXED',  42, 'Original Data Elements'),
    95: ('an',  'FIXED',  42, 'Replacement Amounts'),
    100: ('n',  'LLVAR',  11, 'Receiving Institution ID'),
    128: ('b',  'FIXED',   8, 'MAC 2'),
}


# ═══════════════════════════════════════════════════════════════════════════════
#  BCD / ASCII 編解碼工具
# ═══════════════════════════════════════════════════════════════════════════════

def bcd_encode(digits: str) -> bytes:
    if len(digits) % 2:
        digits = '0' + digits
    out = bytearray()
    for i in range(0, len(digits), 2):
        out.append(int(digits[i:i+2], 16))
    return bytes(out)


def bcd_decode(data: bytes, num_digits: int) -> str:
    """定長數字欄位：奇數位數時補在左邊，取最後 num_digits 位"""
    s = data.hex().upper()
    if len(s) > num_digits:
        s = s[-num_digits:]
    return s


def bcd_decode_var(data: bytes, num_digits: int) -> str:
    """變長（LLVAR/LLLVAR）數字欄位：奇數位數時補在右邊（與 build 一致），取前 num_digits 位。
    例：35 位 Track2 → 18 bytes，最後半個 byte 是補位的 0/F。"""
    return data.hex().upper()[:num_digits]


def is_smartpay_pc(pc: str) -> bool:
    """SmartPay 金融卡交易：0025xx（交易）/ 0026xx（TSB Confirm）"""
    return pc.startswith('0025') or pc.startswith('0026')


def smartpay_decrypt_f35(raw: bytes) -> tuple[bytes, int | None]:
    """解 SmartPay F35（規格 4.x：逐 byte 與遞增的 BCD 值 XOR，99 之後回到 00）。
    規格對起始值的描述不一致（範例 STAN 尾碼 01 卻從 0x89 起跳），所以 100 種起點都試，
    取「前 24 bytes（發卡單位 8 + 帳號 16）最多數字」的那組。回傳 (明文, 起點)；起點 None = 原本就是明文。"""
    head = min(24, len(raw))
    digits = b'0123456789'

    def score(buf: bytes) -> int:
        return sum(1 for b in buf[:head] if b in digits)

    best, best_start, best_score = raw, None, score(raw)
    for start in range(100):
        out = bytes(b ^ int(f"{(start + i) % 100:02d}", 16) for i, b in enumerate(raw))
        sc = score(out)
        if sc > best_score:
            best, best_start, best_score = out, start, sc
    return best, best_start


def ascii_encode(text: str, length: int, pad_char: str = ' ') -> bytes:
    return text.ljust(length, pad_char)[:length].encode('ascii', errors='replace')


# ═══════════════════════════════════════════════════════════════════════════════
#  ISO 8583 解析器
# ═══════════════════════════════════════════════════════════════════════════════

class Iso8583Message:
    """ISO 8583 訊息：解析 + 組包"""

    def __init__(self):
        self.tpdu: bytes = b''
        self.mti: str = ''
        self.fields: dict[int, str] = {}
        self.raw_fields: dict[int, bytes] = {}
        # 規格標 z/n 但實際是「BCD 長度 + 原始 bytes」的 LLVAR 欄位（例：SmartPay F35 加密卡片資料）
        self.bytes_llvar: set[int] = set()
        # 模擬後台的額外檢查結果（例：綠界 TN 回傳比對），會一起推給網頁顯示
        self.checks: list[dict] = []

    # ── 解析 ────────────────────────────────────────────────────────────────

    @classmethod
    def parse(cls, data: bytes, has_tpdu: bool = True,
              mti_encoding: str = 'bcd') -> 'Iso8583Message':
        msg = cls()
        pos = 0

        # TPDU (5 bytes)
        if has_tpdu:
            msg.tpdu = data[pos:pos+5]
            pos += 5

        # MTI
        if mti_encoding == 'bcd':
            msg.mti = bcd_decode(data[pos:pos+2], 4)
            pos += 2
        else:
            msg.mti = data[pos:pos+4].decode('ascii')
            pos += 4

        # Bitmap
        bitmap_bytes = data[pos:pos+8]
        pos += 8
        bitmap = int.from_bytes(bitmap_bytes, 'big')

        # 若 bit 1 為 1，有 secondary bitmap
        has_secondary = bool(bitmap & (1 << 63))
        if has_secondary:
            secondary_bytes = data[pos:pos+8]
            pos += 8
            secondary = int.from_bytes(secondary_bytes, 'big')
        else:
            secondary = 0

        # 解析各欄位
        for bit in range(2, 129):
            if bit <= 64:
                present = bool(bitmap & (1 << (64 - bit)))
            else:
                present = bool(secondary & (1 << (128 - bit)))

            if not present:
                continue

            fdef = FIELD_DEFS.get(bit)
            if not fdef:
                print(f"  [WARN] 未定義的欄位 {bit}，跳過")
                break

            dtype, ltype, max_len, _ = fdef

            try:
                if ltype == 'FIXED':
                    if dtype == 'b':
                        flen = max_len
                        raw = data[pos:pos+flen]
                        pos += flen
                        msg.raw_fields[bit] = raw
                        msg.fields[bit] = raw.hex().upper()
                    elif dtype == 'n':
                        byte_len = (max_len + 1) // 2
                        raw = data[pos:pos+byte_len]
                        pos += byte_len
                        msg.fields[bit] = bcd_decode(raw, max_len)
                    else:
                        flen = max_len
                        raw = data[pos:pos+flen]
                        pos += flen
                        msg.fields[bit] = raw.decode('ascii', errors='replace').rstrip()
                elif ltype == 'LLVAR':
                    ll = bcd_decode(data[pos:pos+1], 2)
                    flen = int(ll)
                    pos += 1
                    if bit == 35 and is_smartpay_pc(msg.fields.get(3, '')):
                        # SmartPay（金融卡）F35：LLVAR n2 + ans..54（發卡單位 8 + 帳號 16 + 備註 30，已 XOR 加密）
                        raw = data[pos:pos+flen]
                        pos += flen
                        msg.raw_fields[bit] = raw
                        msg.fields[bit] = raw.hex().upper()
                        msg.bytes_llvar.add(bit)
                    elif dtype in ('n', 'z'):
                        byte_len = (flen + 1) // 2
                        raw = data[pos:pos+byte_len]
                        pos += byte_len
                        msg.fields[bit] = bcd_decode_var(raw, flen)
                    else:
                        raw = data[pos:pos+flen]
                        pos += flen
                        msg.fields[bit] = raw.decode('ascii', errors='replace')
                elif ltype == 'LLLVAR':
                    lll = bcd_decode(data[pos:pos+2], 4)
                    flen = int(lll)
                    pos += 2
                    if dtype == 'b':
                        raw = data[pos:pos+flen]
                        pos += flen
                        msg.raw_fields[bit] = raw
                        msg.fields[bit] = raw.hex().upper()
                    elif dtype == 'n':
                        byte_len = (flen + 1) // 2
                        raw = data[pos:pos+byte_len]
                        pos += byte_len
                        msg.fields[bit] = bcd_decode_var(raw, flen)
                    else:
                        raw = data[pos:pos+flen]
                        pos += flen
                        msg.raw_fields[bit] = raw
                        msg.fields[bit] = raw.decode('ascii', errors='replace')
            except Exception as e:
                print(f"  [WARN] 解析 Field {bit} 失敗 (pos={pos}): {e}")
                break

        return msg

    # ── 組包 ────────────────────────────────────────────────────────────────

    def build(self, has_tpdu: bool = True,
              mti_encoding: str = 'bcd') -> bytes:
        parts = bytearray()

        # TPDU
        if has_tpdu:
            if self.tpdu:
                # 回應時交換 TPDU 的 source/destination
                tpdu = bytearray(self.tpdu)
                if len(tpdu) == 5:
                    tpdu[1:3], tpdu[3:5] = tpdu[3:5], tpdu[1:3]
                parts.extend(tpdu)
            else:
                parts.extend(b'\x60\x00\x00\x00\x00')

        # MTI
        if mti_encoding == 'bcd':
            parts.extend(bcd_encode(self.mti))
        else:
            parts.extend(self.mti.encode('ascii'))

        # 組欄位資料 + bitmap
        bitmap = 0
        secondary = 0
        field_data = bytearray()

        for bit in sorted(self.fields.keys()):
            if bit < 2 or bit > 128:
                continue

            fdef = FIELD_DEFS.get(bit)
            if not fdef:
                continue

            dtype, ltype, max_len, _ = fdef
            val = self.fields[bit]

            if bit <= 64:
                bitmap |= (1 << (64 - bit))
            else:
                secondary |= (1 << (128 - bit))
                bitmap |= (1 << 63)  # 標記有 secondary bitmap

            if ltype == 'FIXED':
                if dtype == 'b':
                    if bit in self.raw_fields:
                        field_data.extend(self.raw_fields[bit])
                    else:
                        raw = bytes.fromhex(val)
                        field_data.extend(raw.ljust(max_len, b'\x00')[:max_len])
                elif dtype == 'n':
                    padded = val.zfill(max_len)[:max_len]
                    field_data.extend(bcd_encode(padded))
                else:
                    field_data.extend(ascii_encode(val, max_len))
            elif ltype == 'LLVAR':
                if bit in self.bytes_llvar and bit in self.raw_fields:
                    raw = self.raw_fields[bit]
                    field_data.extend(bcd_encode(str(len(raw)).zfill(2)))
                    field_data.extend(raw)
                elif dtype in ('n', 'z'):
                    flen = len(val)
                    field_data.extend(bcd_encode(str(flen).zfill(2)))
                    padded = val if len(val) % 2 == 0 else val + '0'
                    field_data.extend(bcd_encode(padded))
                else:
                    encoded = val.encode('ascii', errors='replace')
                    flen = len(encoded)
                    field_data.extend(bcd_encode(str(flen).zfill(2)))
                    field_data.extend(encoded)
            elif ltype == 'LLLVAR':
                if dtype == 'b':
                    if bit in self.raw_fields:
                        raw = self.raw_fields[bit]
                    else:
                        raw = bytes.fromhex(val)
                    flen = len(raw)
                    field_data.extend(bcd_encode(str(flen).zfill(4)))
                    field_data.extend(raw)
                elif dtype == 'n':
                    flen = len(val)
                    field_data.extend(bcd_encode(str(flen).zfill(4)))
                    padded = val if len(val) % 2 == 0 else val + '0'
                    field_data.extend(bcd_encode(padded))
                else:
                    encoded = val.encode('ascii', errors='replace')
                    flen = len(encoded)
                    field_data.extend(bcd_encode(str(flen).zfill(4)))
                    field_data.extend(encoded)

        # 寫入 bitmap
        parts.extend(bitmap.to_bytes(8, 'big'))
        if bitmap & (1 << 63):
            parts.extend(secondary.to_bytes(8, 'big'))

        parts.extend(field_data)
        return bytes(parts)

    def summary(self) -> str:
        f3 = self.fields.get(3, '?')
        f4 = self.fields.get(4, '?')
        f39 = self.fields.get(39, '?')
        f41 = self.fields.get(41, '?')
        return f"MTI={self.mti} PC={f3} AMT={f4} RC={f39} TID={f41}"


# ═══════════════════════════════════════════════════════════════════════════════
#  規格匹配 + 回應生成
# ═══════════════════════════════════════════════════════════════════════════════

class ResponseGenerator:
    """根據 rules/ 規格和 request 電文生成回應"""

    def __init__(self, rules: dict, default_response_code: str = '00',
                 response_profiles: dict = None):
        self.rules = rules
        self.default_rc = default_response_code
        self.response_profiles = response_profiles or {}
        self.active_bank: str | None = None  # 指定使用哪家銀行規格回應
        self.auth_counter = random.randint(100000, 999999)
        self.rrn_counter = random.randint(100000000000, 999999999999)
        self.overrides: dict[str, str] = {}
        self.field_overrides: dict[str, str] = {}
        self.timeout_mode: str = 'none'
        self.timeout_count: int = 0
        self.tx_since_timeout: int = 0
        self.tx_history: dict[str, dict] = {}  # (bank|tid) → 原始交易欄位
        self.tx_by_qj: dict[str, dict] = {}  # QJ Transaction_No → 原始交易
        self.tx_no_counter = random.randint(100000000000, 999999999999)

    def _next_transaction_no(self) -> str:
        """生成 Transaction_No: Y + YYMMDD + 12 位流水號"""
        self.tx_no_counter += 1
        if self.tx_no_counter > 999999999999:
            self.tx_no_counter = 100000000000
        now = datetime.now()
        return 'Y' + now.strftime('%y%m%d') + str(self.tx_no_counter).zfill(12)

    @staticmethod
    def _parse_f58_tags(raw: bytes) -> list[tuple[bytes, bytes]]:
        """解析 F58 TLV 子 tag（2-byte tag + 1-byte length + data）"""
        tags = []
        i = 0
        while i + 3 <= len(raw):
            tag = raw[i:i+2]
            length = raw[i+2]
            if i + 3 + length > len(raw):
                break
            data = raw[i+3:i+3+length]
            tags.append((tag, data))
            i += 3 + length
        return tags

    @staticmethod
    def _build_f58(tags: list[tuple[bytes, bytes]]) -> bytes:
        """從 tag list 重建 F58 raw bytes"""
        result = b''
        for tag, data in tags:
            result += tag + bytes([len(data)]) + data
        return result

    @staticmethod
    def _parse_ecpay_f56_tags(raw: bytes) -> list[tuple[str, str]]:
        """解析 ECPay F56 TLV（2-byte ASCII tag + 2-byte ASCII length + data）"""
        tags = []
        text = raw.decode('ascii', errors='replace')
        i = 0
        while i + 4 <= len(text):
            tag = text[i:i+2]
            try:
                length = int(text[i+2:i+4])
            except ValueError:
                break
            if i + 4 + length > len(text):
                break
            data = text[i+4:i+4+length]
            tags.append((tag, data))
            i += 4 + length
        return tags

    @staticmethod
    def _build_ecpay_f56(tags: list[tuple[str, str]]) -> bytes:
        """從 tag list 重建 ECPay F56（2-byte tag + 2-byte ASCII length + data）"""
        result = ''
        for tag, data in tags:
            result += tag + str(len(data)).zfill(2) + data
        return result.encode('ascii')

    def _generate_ecpay_f56_response(self, req: 'Iso8583Message',
                                      resp: 'Iso8583Message'):
        """為 ECPay 生成 F56 回應子 tag（TN/AQ/SD）"""
        if 56 not in req.raw_fields and 56 not in req.fields:
            return
        raw = req.raw_fields.get(56, req.fields.get(56, '').encode('ascii'))
        req_tags = self._parse_ecpay_f56_tags(raw)
        resp_tags = list(req_tags)
        existing = {t for t, _ in resp_tags}
        tid = req.fields.get(41, '00000000')
        now = datetime.now()
        if 'TN' not in existing:
            tn = tid + now.strftime('%y%m%d%H%M%S')
            resp_tags.append(('TN', tn.ljust(20)))
        if 'AQ' not in existing:
            resp_tags.append(('AQ', 'ECPay Acquirer'.ljust(32)))
        if 'SD' not in existing:
            resp_tags.append(('SD', 'ECPay SubMerchant'.ljust(80)))
        if 'NI' not in existing:
            resp_tags.append(('NI', 'B00807'))
        if 'MS' not in existing:
            resp_tags.append(('MS', 'NCCC'.ljust(10)))
        new_raw = self._build_ecpay_f56(resp_tags)
        resp.fields[56] = new_raw.decode('ascii', errors='replace')
        resp.raw_fields[56] = new_raw

    @classmethod
    def _f56_tags_of(cls, msg: 'Iso8583Message') -> list[tuple[str, str]] | None:
        """取出訊息 F56 的綠界 tag 清單；沒有 F56 回傳 None"""
        raw = msg.raw_fields.get(56)
        if raw is None:
            if 56 not in msg.fields:
                return None
            raw = msg.fields[56].encode('ascii', errors='replace')
        return cls._parse_ecpay_f56_tags(raw)

    def _apply_f56_tag_overrides(self, resp: 'Iso8583Message',
                                 tag_overrides: dict[str, str]):
        """只改 F56 裡的單一子欄位（例：56.TN），其他 tag 保留，長度碼自動算"""
        tags = self._f56_tags_of(resp)
        if tags is None:
            print(f"  [OVERRIDE] 回應沒有 F56，略過子欄位覆蓋 {list(tag_overrides)}")
            return
        for tag, val in tag_overrides.items():
            val = val[:99]  # 長度碼只有 2 碼
            for i, (t, _) in enumerate(tags):
                if t == tag:
                    tags[i] = (t, val)
                    break
            else:
                tags.append((tag, val))
            print(f"  [OVERRIDE] F56.{tag} = '{val}'（{len(val)} 碼）")
        new_raw = self._build_ecpay_f56(tags)
        resp.fields[56] = new_raw.decode('ascii', errors='replace')
        resp.raw_fields[56] = new_raw

    def _check_ecpay_tn(self, req: 'Iso8583Message', bank: str, tid: str) -> list[dict]:
        """退貨/預授權完成/取消等請求帶回的 F56 TN，跟本機核發過的 TN 比對（內容＋長度）"""
        tags = self._f56_tags_of(req)
        if not tags:
            return []
        req_tn = dict(tags).get('TN')
        if req_tn is None:
            return []
        issued: list[str] = []
        for e in self.tx_history.get(f"{bank}|{tid}", []):
            raw = e['raw'].get(56)
            if raw is None:
                raw = e['resp'].get(56, '').encode('ascii', errors='replace')
            tn = dict(self._parse_ecpay_f56_tags(raw)).get('TN')
            if tn is not None:
                issued.append(tn)
        got = f"'{req_tn}'（{len(req_tn)} 碼）"
        name = '綠界授權單號 TN 回傳比對'
        if req_tn in issued:
            ok, detail = True, f"收到 {got}，與本機核發的單號完全一致"
        else:
            same = next((t for t in reversed(issued) if t.strip() and t.strip() == req_tn.strip()), None)
            cut = next((t for t in reversed(issued)
                        if req_tn.strip() and t.startswith(req_tn.strip()) and t != req_tn), None)
            if same is not None:
                ok, detail = False, f"內容相同但長度不同：核發 '{same}'（{len(same)} 碼），收到 {got}，疑似被補空白或去空白"
            elif cut is not None:
                ok, detail = False, f"疑似被截斷：核發 '{cut}'（{len(cut)} 碼），收到 {got}"
            elif not issued:
                ok, detail = None, f"收到 {got}；本機沒有此 TID 的核發紀錄（模擬後台重開過？），無法比對"
            else:
                ok, detail = False, f"收到 {got}，不在本機核發過的 {len(issued)} 筆 TN 中"
        mark = {True: 'OK', False: 'NG', None: '--'}[ok]
        print(f"  [CHECK] {name} {mark}: {detail}")
        return [{'name': name, 'ok': ok, 'detail': detail}]

    def _generate_ecpay_f58_response(self, req: 'Iso8583Message',
                                      resp: 'Iso8583Message'):
        """為 ECPay 生成 F58 分期(Table 20)/紅利(Table 21) 回應"""
        if 58 not in req.raw_fields and 58 not in req.fields:
            return
        raw = req.raw_fields.get(58, req.fields.get(58, '').encode('ascii'))
        text = raw.decode('ascii', errors='replace')
        if len(text) < 4:
            return
        table_id = text[2:4] if len(text) >= 4 else ''
        try:
            amount_cents = int(req.fields.get(4, '0'))
        except ValueError:
            amount_cents = 0
        if table_id == '20' and amount_cents > 0:
            period = 3
            if len(text) >= 7:
                try:
                    p = int(text[5:7])
                    if 1 <= p <= 99:
                        period = p
                except ValueError:
                    pass
            monthly = amount_cents // (period * 100)
            first = (amount_cents // 100) - monthly * (period - 1)
            f58_resp = (
                'I' +
                str(period).zfill(2) +
                str(first).zfill(8) +
                str(monthly).zfill(8) +
                '0' * 6 +
                '00'
            )
            resp.fields[58] = f58_resp
            if 58 in resp.raw_fields:
                del resp.raw_fields[58]
        elif table_id == '21' and amount_cents > 0:
            amount_yuan = amount_cents // 100
            f58_resp = (
                '000000' +
                '0' +
                '00' +
                'P' +
                str(amount_yuan).zfill(10) +
                str(amount_yuan).zfill(10) +
                '0' * 12
            )
            resp.fields[58] = f58_resp
            if 58 in resp.raw_fields:
                del resp.raw_fields[58]

    def _inject_f58_qj(self, resp: 'Iso8583Message', tx_no: str | None = None):
        """在 F58 中注入/替換 QJ (Transaction_No) tag"""
        if 58 not in resp.raw_fields:
            return
        tags = self._parse_f58_tags(resp.raw_fields[58])
        if tx_no is None:
            tx_no = self._next_transaction_no()
        new_tags = [(t, d) for t, d in tags if t != b'QJ']
        new_tags.append((b'QJ', tx_no.encode('ascii')))
        new_raw = self._build_f58(new_tags)
        resp.raw_fields[58] = new_raw
        resp.fields[58] = new_raw.decode('ascii', errors='replace')

    def _extract_qj_from_f58(self, msg: 'Iso8583Message') -> str | None:
        """從 F58 中提取 QJ Transaction_No"""
        if 58 not in msg.raw_fields:
            return None
        tags = self._parse_f58_tags(msg.raw_fields[58])
        for tag, data in tags:
            if tag == b'QJ':
                val = data.decode('ascii', errors='replace').strip()
                return val if val and val != 'Y' else None
        return None

    # ── GP SmartPay（GPAP EDC ISO8583 V3：4.14～4.17、4.11）───────────────────
    # 以 GP 主規格 GPAP_EDC_ISO8583_20241107_V3_Draft.md 為準（實機 GPEDC 照這份）。
    # 不要用 G_SmartPay刷卡機規格書.md（CARDPOOL 段，TAG 放 F57），實機會判 FAILURE。
    GP_SP_ORIGINAL_PCS = {
        '002542': ('002525', '002541'),  # 取消消費扣款 → 原消費扣款
        '002543': ('002525', '002541'),  # 退費 → 原消費扣款
        '002552': ('002551',),           # 授權完成 → 原預先授權
    }
    GP_SP_TAG_FIELD = 59                 # TAG 放 F59（LLLVAR，BCD 2 bytes 長度）

    @staticmethod
    def _gp_sp_tags(raw: bytes) -> dict[str, bytes]:
        """F59 TLV：Table ID(2 ascii) + Length(1 binary) + Data"""
        tags, i = {}, 0
        while i + 3 <= len(raw):
            tid = raw[i:i+2].decode('ascii', errors='replace')
            ln = raw[i+2]
            tags[tid] = raw[i+3:i+3+ln]
            i += 3 + ln
        return tags

    def _generate_gp_smartpay_response(self, req: 'Iso8583Message',
                                       resp: 'Iso8583Message', rc: str,
                                       tx_name: str | None):
        """依 GPAP V3 4.14～4.17 補 F35/F37/F38/F42/F59"""
        pc = req.fields.get(3, '')
        mti = req.mti
        amount = req.fields.get(4, '')
        fno = self.GP_SP_TAG_FIELD

        # F35 解密（只印 log，回應照原 bytes 帶回）
        if 35 in req.raw_fields and 35 in req.bytes_llvar:
            plain, start = smartpay_decrypt_f35(req.raw_fields[35])
            issuer = plain[:8].decode('ascii', errors='replace')
            pan = plain[8:24].decode('ascii', errors='replace')
            how = '明文' if start is None else f'XOR 起點 {start:02d}'
            print(f"  [SmartPay] F35 解密（{how}）：發卡單位={issuer} 帳號={pan}")

        req_tags = self._gp_sp_tags(req.raw_fields.get(fno, b''))
        if req_tags:
            shown = {k: (v.hex().upper() if k == 'S2' else v.decode('ascii', errors='replace'))
                     for k, v in req_tags.items()}
            print(f"  [SmartPay] F59 請求 TAG：{shown}")
        if 57 in req.fields:
            print("  [SmartPay][WARN] 請求帶了 F57，GPAP V3 的 SmartPay TAG 應放 F59")

        tags: list[tuple[bytes, bytes]] = []
        if '29' in req_tags:                       # Sub-batch Number：帶回（SmartPay = 0003）
            tags.append((b'29', req_tags['29']))

        if mti == '0500':                          # 結帳：F59 為 C，只帶回 Tag 29
            if tags:
                self._gp_sp_set_f59(resp, tags)
            return

        # F42：0210/0212 回帶（退費 4.16 的回應不帶）
        if 42 in req.fields and pc != '002543':
            resp.fields[42] = req.fields[42]

        # 取消/退費/授權完成：F37 帶原消費扣款的 RRN（GPAP 3.14），回應 RRN 照帶
        if mti in ('0100', '0200') and pc in self.GP_SP_ORIGINAL_PCS:
            orig_rrn = req.fields.get(37, '')
            tid = req.fields.get(41, '')
            orig = None
            for entry in reversed(self.tx_history.get(f"GP_SmartPay|{tid}", [])):
                if (entry['req'].get(3) in self.GP_SP_ORIGINAL_PCS[pc]
                        and entry['resp'].get(37) == orig_rrn):
                    orig = entry
                    break
            if orig_rrn:
                resp.fields[37] = orig_rrn         # Same as Original Sale
            if orig:
                print(f"  [SmartPay] 找到原交易 RRN={orig_rrn} Auth={orig['resp'].get(38)}")
                if orig['resp'].get(38):
                    resp.fields[38] = orig['resp'][38]
                src_req, src_raw = orig['req'], orig['raw_req']
            else:
                print(f"  [SmartPay] 找不到原交易 RRN={orig_rrn}（TID={tid}），F35 改帶回請求值")
                src_req, src_raw = req.fields, req.raw_fields
            # F35 只有取消 (4.15) 的 0210 要帶
            if pc == '002542' and 35 in src_raw:
                resp.fields[35] = src_req[35]
                resp.raw_fields[35] = src_raw[35]
                resp.bytes_llvar.add(35)

        approved = rc == '00'
        if mti in ('0100', '0200'):
            # 0210：S5、S8（O）、S9（Y）、SB（Y：主機日期時間；取消/退費帶回原交易日期時間）
            # 不帶 S6/S7：GPEDC 1.048 只在 SMARTPAY_RATE_TYPE=2 時把 hex 轉回字元，
            # 其他設定直接 Long.parseLong(hex 字串)，帶「+000…」必定 NumberFormatException（正式主機也不帶）
            # S9 一定要帶：GPEDC 組 0202 時直接拿 0210 的 S9，缺了會 NPE 卡在「資料處理中」
            now = datetime.now()
            if approved:
                roc_yy = f"{(now.year - 1911) % 100:02d}"
                tags += [
                    (b'S5', (roc_yy + now.strftime('%m%d')).encode('ascii')),
                    (b'S8', b'SIMULATOR PROMO '),
                ]
            tags.append((b'S9', b'4001' if approved else b'2999'))
            sb = req_tags.get('SB')
            if not (sb and len(sb) == 14 and pc in ('002542', '002543')):
                sb = now.strftime('%Y%m%d%H%M%S').encode('ascii')
            tags.append((b'SB', sb))
        else:
            # 0212：S8（消費扣款 Y）、S9（Y）
            if pc in ('002525', '002541'):
                tags.append((b'S8', b'SIMULATOR PROMO '))
            tags.append((b'S9', b'4001' if approved else b'2999'))

        self._gp_sp_set_f59(resp, tags)

    def _gp_sp_set_f59(self, resp: 'Iso8583Message', tags: list[tuple[bytes, bytes]]):
        fno = self.GP_SP_TAG_FIELD
        data = b''.join(t + bytes([len(v)]) + v for t, v in tags)
        resp.fields[fno] = data.decode('ascii')    # 值都是 ASCII，build 會照原 bytes 送出
        resp.raw_fields[fno] = data
        print(f"  [SmartPay] F59 回應 TAG：" + ', '.join(f"{t.decode()}={v.decode()}" for t, v in tags))

    def _next_auth_code(self) -> str:
        self.auth_counter += 1
        if self.auth_counter > 999999:
            self.auth_counter = 100000
        return str(self.auth_counter)

    def _next_rrn(self) -> str:
        self.rrn_counter += 1
        if self.rrn_counter > 999999999999:
            self.rrn_counter = 100000000000
        return str(self.rrn_counter)

    def should_timeout(self) -> bool:
        if self.timeout_mode == 'none':
            return False
        if self.timeout_mode == 'all':
            return True
        if self.timeout_mode == 'next':
            if self.timeout_count > 0:
                self.timeout_count -= 1
                return True
            self.timeout_mode = 'none'
            return False
        if self.timeout_mode == 'random':
            return random.random() < 0.3
        return False

    def _lookup_original(self, bank: str, tid: str, req: 'Iso8583Message') -> dict | None:
        """從交易歷史中查找退貨/取消對應的原始交易"""
        bank_tid = f"{bank}|{tid}"
        history = self.tx_history.get(bank_tid, [])
        if not history:
            print(f"  [HISTORY] 回查失敗: {bank_tid} 無歷史紀錄")
            return None

        ref_auth = req.fields.get(38, '')
        ref_rrn = req.fields.get(37, '')

        # 從 F56 提取原始 RRN（格式：Y + 12 位 RRN + 點數資料）
        f56 = req.fields.get(56, '')
        if f56.startswith('Y') and len(f56) >= 13:
            ref_rrn_from_f56 = f56[1:13]
        else:
            ref_rrn_from_f56 = ''

        # 1. 用 Auth Code 精確匹配
        if ref_auth:
            for entry in reversed(history):
                if entry['resp'].get(38) == ref_auth:
                    print(f"  [HISTORY] 回查成功 (Auth Code={ref_auth})")
                    return entry

        # 2. 用 RRN 精確匹配（直接欄位或從 F56 提取）
        for rrn in (ref_rrn, ref_rrn_from_f56):
            if rrn:
                for entry in reversed(history):
                    if entry['resp'].get(37) == rrn:
                        print(f"  [HISTORY] 回查成功 (RRN={rrn})")
                        return entry

        # 3. Fallback: 最近一筆
        print(f"  [HISTORY] 回查 fallback: 使用最近一筆交易")
        return history[-1]

    def _is_concrete_expected(self, exp: str) -> bool:
        """判斷 expected 值是否為具體比對值（非 NOT_NULL 等通配符）"""
        if not exp:
            return False
        if exp in ('NOT_NULL', 'MUST_EXIST', 'MUST_NOT_EXIST'):
            return False
        if exp.startswith('IF_EXIST:'):
            return False
        return True

    def _score_rule(self, rule_fields: list, fields: dict[int, str]) -> int:
        """計算規則與實際欄位的匹配分數（具體值吻合 +1，不吻合 -100）"""
        score = 0
        for f in rule_fields:
            fid_str = str(f.get('id', ''))
            if not fid_str.startswith('REQ_'):
                continue
            try:
                fid = int(fid_str[4:])
            except ValueError:
                continue
            exp = f.get('expected', '')
            if not self._is_concrete_expected(exp):
                continue
            actual = fields.get(fid, '')
            if exp.startswith('REGEX:'):
                pattern = exp[6:]
                if actual and re.match(pattern, actual):
                    score += 1
                else:
                    score -= 100
            elif actual == exp:
                score += 1
            else:
                score -= 100
        return score

    def match_rule(self, mti: str, fields: dict[int, str]) -> tuple:
        """依 MTI + 欄位匹配規格，回傳 (bank, tx_name, rule)
        先篩 MTI + PC，再用 F22 等具體欄位值計算匹配分數，分數最高者勝出。
        """
        pc = fields.get(3, '')

        def _search(banks):
            results = []
            for bank_name, bank_rules in banks:
                for tx_name, tx_config in bank_rules.items():
                    steps = tx_config.get('steps', [])
                    for step in steps:
                        if step.get('mti', '') != mti:
                            continue
                        rule_fields = step.get('fields', [])
                        rule_pc = None
                        for f in rule_fields:
                            if str(f.get('id', '')) == 'REQ_3':
                                exp = f.get('expected', '')
                                if self._is_concrete_expected(exp):
                                    rule_pc = exp
                                break
                        if rule_pc and pc and rule_pc != pc:
                            continue
                        pc_match = 1 if (rule_pc and rule_pc == pc) else 0
                        field_score = self._score_rule(rule_fields, fields)
                        results.append((
                            pc_match, field_score,
                            bank_name, tx_name, step
                        ))
            return results

        # 先搜 active_bank（含對應的 _SmartPay 子規格）
        candidates = []
        if self.active_bank:
            priority_banks = []
            if self.active_bank in self.rules:
                priority_banks.append((self.active_bank, self.rules[self.active_bank]))
            sub_key = f"{self.active_bank}_SmartPay"
            if sub_key in self.rules:
                priority_banks.append((sub_key, self.rules[sub_key]))
            if priority_banks:
                candidates = _search(priority_banks)
                candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
        if not candidates:
            candidates = _search(self.rules.items())

        if not candidates:
            return (None, None, None)

        candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
        best = candidates[0]
        return (best[2], best[3], best[4])

    def generate_response(self, req: Iso8583Message) -> Iso8583Message:
        """依 request 生成 response（使用 response profile 或通用邏輯）"""
        resp = Iso8583Message()
        resp.tpdu = req.tpdu

        # Response MTI
        req_mti = req.mti
        default_mti_map = {
            '0100': '0110', '0200': '0210', '0202': '0212',
            '0220': '0230',
            '0300': '0310', '0320': '0330',
            '0400': '0410', '0420': '0430',
            '0500': '0510', '0800': '0810',
        }

        bank, tx_name, rule = self.match_rule(req_mti, req.fields)

        # 決定使用哪個 profile
        profile_bank = self.active_bank or bank
        # 指定 GP 時，命中的若是 GP_SmartPay 子規格，改用 SmartPay 自己的回應設定
        if (bank and bank.endswith('_SmartPay') and bank in self.response_profiles
                and (not self.active_bank or bank == f"{self.active_bank}_SmartPay")):
            profile_bank = bank
        profile = self.response_profiles.get(profile_bank)

        # 取得 MTI mapping
        if profile and 'mti_map' in profile:
            resp.mti = profile['mti_map'].get(req_mti,
                       default_mti_map.get(req_mti,
                       str(int(req_mti) + 10).zfill(4)))
        else:
            resp.mti = default_mti_map.get(req_mti,
                       str(int(req_mti) + 10).zfill(4))

        # 決定回應碼
        override_key = f"{bank}|{tx_name}" if bank else None
        if override_key and override_key in self.overrides:
            rc = self.overrides[override_key]
        else:
            rc = self.default_rc

        now = datetime.now()

        # === 使用 response profile 生成回應 ===
        if profile and 'response_rules' in profile:
            rules_set = profile['response_rules']
            # 優先找 MTI 專屬規則，否則用 default
            rr = rules_set.get(req_mti, rules_set.get('default', {}))

            # Echo fields
            for fid in rr.get('echo', []):
                if fid in req.fields:
                    resp.fields[fid] = req.fields[fid]
                    if fid in req.raw_fields:
                        resp.raw_fields[fid] = req.raw_fields[fid]

            # Generate fields
            for fid_str, gen_type in rr.get('generate', {}).items():
                fid = int(fid_str)
                if gen_type == 'time':
                    resp.fields[fid] = now.strftime('%H%M%S')
                elif gen_type == 'date':
                    resp.fields[fid] = now.strftime('%m%d')
                elif gen_type == 'year_date':
                    resp.fields[fid] = now.strftime('%Y')
                elif gen_type == 'rrn':
                    resp.fields[fid] = req.fields.get(37, self._next_rrn())
                elif gen_type == 'auth_code':
                    resp.fields[fid] = self._next_auth_code()
                elif gen_type == 'response_code':
                    resp.fields[fid] = rc

            # Conditional fields
            for fid_str, cond_type in rr.get('conditional', {}).items():
                fid = int(fid_str)
                if cond_type == 'echo_if_present':
                    if fid in req.fields:
                        resp.fields[fid] = req.fields[fid]
                        if fid in req.raw_fields:
                            resp.raw_fields[fid] = req.raw_fields[fid]
                elif cond_type == 'emv_response':
                    if fid in req.fields:
                        # 模擬 EMV 回應：Tag 8A (ARC)
                        resp.fields[fid] = '8A023030'
                        resp.raw_fields[fid] = bytes.fromhex('8A023030')

        else:
            # === Fallback: 通用回應邏輯（無 profile 時）===
            echo_fields = [2, 3, 4, 11, 14, 41, 42, 49]
            for fid in echo_fields:
                if fid in req.fields:
                    resp.fields[fid] = req.fields[fid]
                    if fid in req.raw_fields:
                        resp.raw_fields[fid] = req.raw_fields[fid]

            resp.fields[12] = now.strftime('%H%M%S')
            resp.fields[13] = now.strftime('%m%d')
            resp.fields[37] = req.fields.get(37, self._next_rrn())
            resp.fields[38] = self._next_auth_code()
            resp.fields[39] = rc

            if req_mti == '0800' and 59 not in req.fields:
                resp.fields[59] = '0' * 32

            if 54 in req.fields:
                resp.fields[54] = req.fields[54]
            if 55 in req.fields:
                resp.fields[55] = '8A023030'
                resp.raw_fields[55] = bytes.fromhex('8A023030')

            if 60 in req.fields:
                resp.fields[60] = req.fields[60]
            if 62 in req.fields:
                resp.fields[62] = req.fields[62]

            if req_mti == '0500':
                resp.fields[63] = req.fields.get(63, '000000000000')

        # GP 分期回應：在 F63 追加 Table 31（分期資料）+ Table 32（手續費）
        if profile_bank == 'GP' and 63 in req.fields and 4 in req.fields:
            f63_req = req.fields[63]
            idx = f63_req.find('10')
            if idx >= 0 and idx + 12 <= len(f63_req) and f63_req[idx+2:idx+12].isdigit():
                merch_num = f63_req[idx+2:idx+12]
                pppp = merch_num[6:10]
                period = int(pppp[:2])
                if period > 0:
                    try:
                        amount_yuan = int(req.fields[4]) // 100
                    except ValueError:
                        amount_yuan = 0
                    if amount_yuan > 0:
                        monthly = amount_yuan // period
                        first = amount_yuan - monthly * (period - 1)
                        monthly_str = str(monthly).zfill(9)
                        duration_str = str(period).zfill(3)
                        first_str = str(first).zfill(9)
                        t31 = chr(0x00) + chr(0x33) + '31' + merch_num + monthly_str + duration_str + first_str
                        t32 = chr(0x00) + chr(0x09) + '32' + '0000000'
                        base_f63 = resp.fields.get(63, f63_req)
                        resp.fields[63] = base_f63 + t31 + t32
                        if 63 in resp.raw_fields:
                            del resp.raw_fields[63]

        # 台新TSB 分期回應：F63 填入分期計算資料 (64 bytes)
        if profile_bank == '台新TSB' and req.fields.get(27) == '02' and 4 in req.fields:
            try:
                amount_cents = int(req.fields[4])
            except ValueError:
                amount_cents = 0
            if amount_cents > 0:
                period = 3
                req_f63 = req.fields.get(63, '')
                if len(req_f63) >= 2 and req_f63[:2].isdigit() and int(req_f63[:2]) > 0:
                    period = int(req_f63[:2])
                monthly_cents = amount_cents // period
                first_cents = amount_cents - monthly_cents * (period - 1)
                resp.fields[63] = (
                    str(period).zfill(2) +
                    str(first_cents).zfill(12) +
                    str(monthly_cents).zfill(12) +
                    '0' * 12 +  # 手續費
                    '0' * 12 +  # 首期手續費
                    '0' * 12 +  # 每期手續費
                    '00'        # Filler
                )
                if 63 in resp.raw_fields:
                    del resp.raw_fields[63]

        # 台新TSB 紅利回應：F56 填入點數折抵資料 (51 bytes)
        if profile_bank == '台新TSB' and req.fields.get(27) == '01' and 4 in req.fields:
            try:
                amount_cents = int(req.fields[4])
            except ValueError:
                amount_cents = 0
            if amount_cents > 0:
                amount_yuan = amount_cents // 100
                order_no = resp.fields.get(37, '000000000000')[:12].ljust(12)
                resp.fields[56] = (
                    'Y' +
                    order_no +
                    str(amount_yuan).zfill(7) +   # 折抵點數（模擬 1:1）
                    str(amount_cents).zfill(12) +  # 折抵金額
                    '0' * 12 +                     # 實付金額（全額折抵）
                    '0099999'                      # 剩餘點數
                )
                if 56 in resp.raw_fields:
                    del resp.raw_fields[56]

        # SmartPay 回應：依銀行決定 TAG/Field
        # GP → F59 + TAG S9 | TSB → F58 + TAG F9
        pc = req.fields.get(3, '')
        is_smartpay = pc.startswith('0025') or pc.startswith('0026') or pc.startswith('9200')
        if profile_bank == 'GP_SmartPay':
            self._generate_gp_smartpay_response(req, resp, rc, tx_name)
        elif is_smartpay and (profile_bank in ('GP', 'SmartPay') or
                (not profile_bank and is_smartpay)):
            if profile_bank == 'GP':
                tag_id = b'S9'
                field_no = 59   # GPAP V3：SmartPay TAG 在 F59
            else:
                tag_id = b'F9'
                field_no = 58
            if not pc.startswith('9200'):
                tag_data = tag_id + b'\x04'
                if rc == '00':
                    tag_data += b'4001'
                else:
                    tag_data += b'2999'
                resp.fields[field_no] = tag_data.decode('ascii', errors='replace')
                resp.raw_fields[field_no] = tag_data

        # ── 綠界ECPay F56 回應（TN/AQ/SD）──
        if profile_bank == '綠界ECPay':
            self._generate_ecpay_f56_response(req, resp)
            self._generate_ecpay_f58_response(req, resp)

        # ── 台新TSB F58 QJ Transaction_No ──
        pc = req.fields.get(3, '')
        tid = req.fields.get(41, '')
        generated_qj = None
        if profile_bank == '台新TSB' and 58 in resp.raw_fields:
            generated_qj = self._next_transaction_no()
            self._inject_f58_qj(resp, generated_qj)

        # ── 台新TSB F3=390000 交易識別碼查詢原始卡號 ──
        if profile_bank == '台新TSB' and pc == '390000':
            qj = self._extract_qj_from_f58(req)
            if qj:
                orig = self.tx_by_qj.get(qj)
                if orig:
                    orig_req = orig['req']
                    if 2 in orig_req:
                        resp.fields[2] = orig_req[2]
                        if 2 in orig.get('raw', {}):
                            resp.raw_fields[2] = orig['raw_req'][2]
                    if 14 in orig_req:
                        resp.fields[14] = orig_req[14]
                    print(f"  [HISTORY] QJ 查詢成功: {qj} → PAN={resp.fields.get(2, '?')}")
                else:
                    print(f"  [HISTORY] QJ 查詢失敗: {qj} 無歷史紀錄")

        # ── 退貨/取消回查原始交易 ──
        is_refund_or_void = pc[:2] in ('02', '20', '22', '32')
        if is_refund_or_void and tid:
            orig = self._lookup_original(profile_bank, tid, req)
            if orig:
                orig_resp = orig['resp']
                orig_req = orig['req']
                amt_in_resp = resp.fields.get(4, '').replace('0', '')
                if not amt_in_resp and 4 in orig_resp:
                    resp.fields[4] = orig_resp[4]
                # F56: 退貨 request 的 F56 只帶 RRN 做查詢用，response 應回傳原始交易的完整紅利資料
                if 56 in orig_resp:
                    resp.fields[56] = orig_resp[56]
                    if 56 in orig.get('raw', {}):
                        resp.raw_fields[56] = orig['raw'][56]
                # F58: 用原始交易的版本覆蓋（含 QJ Transaction_No）
                if 58 in orig_resp:
                    resp.fields[58] = orig_resp[58]
                    if 58 in orig.get('raw', {}):
                        resp.raw_fields[58] = orig['raw'][58]

        # 全域欄位覆蓋（Web UI 設定的）；"56.TN" 這種 key＝只改綠界 F56 裡的單一 tag
        f56_tag_overrides: dict[str, str] = {}
        for fid_str, val in self.field_overrides.items():
            m = re.fullmatch(r'56\.([A-Z0-9]{2})', fid_str.strip().upper())
            if m:
                f56_tag_overrides[m.group(1)] = val
                continue
            try:
                fid = int(fid_str)
                resp.fields[fid] = val
                resp.raw_fields.pop(fid, None)  # raw bytes 優先於 fields，不清掉覆蓋會無效（例：F55）
            except ValueError:
                pass
        if f56_tag_overrides:
            if profile_bank == '綠界ECPay':
                self._apply_f56_tag_overrides(resp, f56_tag_overrides)
            else:
                print(f"  [OVERRIDE] F56 子欄位覆蓋只支援綠界ECPay（目前 {profile_bank or '未匹配'}），略過")

        # ── 綠界：請求帶回的 TN 跟核發過的比對 ──
        if profile_bank == '綠界ECPay' and tid:
            resp.checks = self._check_ecpay_tn(req, profile_bank, tid)

        # ── 儲存交易到歷史（銷售/預授權等主交易，回應碼 00）──
        is_primary = pc[:2] in ('00', '30') and req_mti in ('0100', '0200') and rc == '00'
        if is_primary and tid:
            entry = {
                'resp': {k: v for k, v in resp.fields.items()},
                'req': {k: v for k, v in req.fields.items()},
                'raw': {k: v for k, v in resp.raw_fields.items()},
                'raw_req': {k: v for k, v in req.raw_fields.items()},
            }
            bank_tid = f"{profile_bank}|{tid}"
            if bank_tid not in self.tx_history:
                self.tx_history[bank_tid] = []
            self.tx_history[bank_tid].append(entry)
            if generated_qj:
                self.tx_by_qj[generated_qj] = entry
            invoice = req.fields.get(62, '')
            print(f"  [HISTORY] 儲存: bank={profile_bank} tid={tid} invoice={invoice} qj={generated_qj or '—'}")

        return resp


# ═══════════════════════════════════════════════════════════════════════════════
#  規格檔載入
# ═══════════════════════════════════════════════════════════════════════════════

def load_rules(rules_dir: str) -> dict:
    merged = {}
    if not os.path.isdir(rules_dir):
        print(f"[WARN] 規格目錄不存在: {rules_dir}")
        return merged
    for fname in sorted(os.listdir(rules_dir)):
        if not fname.endswith('.json') or fname.startswith('_'):
            continue
        fpath = os.path.join(rules_dir, fname)
        try:
            with open(fpath, 'r', encoding='utf-8') as f:
                data = json.load(f)
                merged.update(data)
        except Exception as e:
            print(f"[WARN] 讀取 {fname} 失敗: {e}")
    return merged


def load_response_profiles(rules_dir: str) -> dict:
    """載入回應欄位定義檔"""
    profile_path = os.path.join(rules_dir, '_response_profiles.json')
    if not os.path.isfile(profile_path):
        print("[INFO] 未找到 _response_profiles.json，使用通用回應")
        return {}
    try:
        with open(profile_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            # 移除 _comment 等非銀行欄位
            return {k: v for k, v in data.items() if not k.startswith('_')}
    except Exception as e:
        print(f"[WARN] 讀取 _response_profiles.json 失敗: {e}")
        return {}


def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'


_PS_LIST_IPS = r"""[Console]::OutputEncoding=[Text.Encoding]::UTF8
@(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | ForEach-Object {
  $a = Get-NetAdapter -InterfaceIndex $_.InterfaceIndex -ErrorAction SilentlyContinue
  [pscustomobject]@{ ip=$_.IPAddress; alias=$_.InterfaceAlias; media="$($a.PhysicalMediaType)"; desc="$($a.InterfaceDescription)"; up=("$($a.Status)" -eq 'Up') }
}) | ConvertTo-Json -Compress"""

_VIRTUAL_HINTS = ('virtual', 'vpn', 'pangp', 'vmware', 'hyper-v', 'vethernet',
                  'tap-', 'wintun', 'tailscale', 'zerotier', 'loopback')


def _classify_nic(alias: str, media: str, desc: str) -> str:
    """wifi / ethernet / usb（手機 USB 網路分享）/ virtual（VPN、虛擬機）"""
    d = f'{alias} {desc}'.lower()
    if any(h in d for h in _VIRTUAL_HINTS):
        return 'virtual'
    if '802.11' in media or 'wi-fi' in d or 'wifi' in d or 'wireless' in d or 'wlan' in d:
        return 'wifi'
    if 'apple mobile' in d or ('remote ndis' in d) or 'usb' in d:
        return 'usb'
    return 'ethernet'


_KIND_ORDER = {'wifi': 0, 'ethernet': 1, 'usb': 2, 'virtual': 3}
_KIND_LABEL = {'wifi': 'Wi-Fi', 'ethernet': '有線網路', 'usb': '手機 USB 網路', 'virtual': 'VPN／虛擬網卡'}


def get_local_ips() -> list[dict]:
    """列出本機所有 IPv4（排除 127/169.254），Wi-Fi 排最前面。
    電腦同時接多張網卡時（例如 iPhone USB 網路分享＋Wi-Fi），預設路由那張不一定是 EDC 所在網段，
    所以全部列給前端選。Windows 用 Get-NetIPAddress 拿網卡名稱與類型（約 2~3 秒，呼叫端放 thread）。"""
    items: list[dict] = []
    if os.name == 'nt':
        try:
            import subprocess
            out = subprocess.run(
                ['powershell', '-NoProfile', '-NonInteractive', '-Command', _PS_LIST_IPS],
                capture_output=True, timeout=15, creationflags=0x08000000)
            raw = json.loads(out.stdout.decode('utf-8', 'replace') or '[]')
            if isinstance(raw, dict):
                raw = [raw]
            for r in raw:
                if r.get('up') is False:
                    continue
                kind = _classify_nic(r.get('alias', ''), r.get('media', ''), r.get('desc', ''))
                items.append({'ip': r['ip'], 'alias': r.get('alias', ''), 'desc': r.get('desc', ''),
                              'kind': kind, 'label': _KIND_LABEL[kind]})
        except Exception as e:
            print(f"[WARN] 列舉網卡失敗，改用預設路由 IP: {e}")
    if not items:
        try:
            ips = socket.gethostbyname_ex(socket.gethostname())[2]
        except Exception:
            ips = []
        for ip in ips:
            if not ip.startswith(('127.', '169.254.')):
                items.append({'ip': ip, 'alias': '', 'desc': '', 'kind': 'ethernet', 'label': '網路'})
    default_ip = get_local_ip()
    for it in items:
        it['default_route'] = it['ip'] == default_ip
    if default_ip != '127.0.0.1' and not any(it['ip'] == default_ip for it in items):
        items.append({'ip': default_ip, 'alias': '', 'desc': '', 'kind': 'ethernet',
                      'label': '網路', 'default_route': True})
    items.sort(key=lambda it: (_KIND_ORDER.get(it['kind'], 9), not it['default_route']))
    return items


def pick_host_ip(ips: list[dict]) -> str:
    """預設顯示的 IP：有 Wi-Fi 用 Wi-Fi，否則第一張實體網卡，都沒有才用預設路由。"""
    return ips[0]['ip'] if ips else get_local_ip()


# ═══════════════════════════════════════════════════════════════════════════════
#  TCP Server — 主角
# ═══════════════════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════════════
#  綠界 SCP 主機模擬（ecpayment /1.0.0/Cashier/*）
# ═══════════════════════════════════════════════════════════════════════════════
#  SCP 打綠界主機：POST JSON {"MerchantID", "RqHeader", "Data"}
#  Data = Base64( AES-128-CBC/PKCS7( URLEncode(JSON) ) )，金鑰 HashKey/HashIV
#  回應：{"MerchantID", "RpHeader", "TransCode", "TransMsg", "Data"}
#  主要用途：收款/退貨不回應 → 驗證 SCP 會不會自動送 QueryTrade 發查

# 綠界公開的 stage 測試特店 3002607 金鑰
ECPAY_STAGE_HASH_KEY = 'pwFHCqoQZGmho4w6'
ECPAY_STAGE_HASH_IV = 'EkRm7iFT261dpevs'


class EcpayScpHost:
    def __init__(self, hash_key: str = ECPAY_STAGE_HASH_KEY,
                 hash_iv: str = ECPAY_STAGE_HASH_IV,
                 trade_mode: str = 'hang', query_mode: str = 'success'):
        self.key = hash_key.encode()
        self.iv = hash_iv.encode()
        self.trade_mode = trade_mode    # GenPaymentCode/Refund: hang | success
        self.query_mode = query_mode    # QueryTrade: success | not_found
        self.trades: dict[str, dict] = {}  # MerchantTradeNo → 收款請求資訊

    def _cipher(self):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        return Cipher(algorithms.AES(self.key), modes.CBC(self.iv))

    def decrypt(self, data_b64: str) -> dict:
        import base64
        from urllib.parse import unquote_plus
        d = self._cipher().decryptor()
        pt = d.update(base64.b64decode(data_b64)) + d.finalize()
        pt = pt[:-pt[-1]]
        return json.loads(unquote_plus(pt.decode('utf-8')))

    def encrypt(self, obj: dict) -> str:
        import base64
        from urllib.parse import quote_plus
        raw = quote_plus(json.dumps(obj, ensure_ascii=False, separators=(',', ':'))).encode()
        pad = 16 - len(raw) % 16
        e = self._cipher().encryptor()
        return base64.b64encode(e.update(raw + bytes([pad]) * pad) + e.finalize()).decode()

    @staticmethod
    def find_key(obj, key: str):
        """遞迴找第一個符合的 key（請求明文結構不完全確定）"""
        if isinstance(obj, dict):
            if key in obj:
                return obj[key]
            for v in obj.values():
                found = EcpayScpHost.find_key(v, key)
                if found is not None:
                    return found
        return None

    @staticmethod
    def flatten(obj, prefix: str = '') -> dict[str, str]:
        out = {}
        for k, v in obj.items():
            name = f'{prefix}{k}'
            if isinstance(v, dict):
                out.update(EcpayScpHost.flatten(v, f'{name}.'))
            else:
                out[name] = str(v)
        return out

    def build_response(self, merchant_id: str, plain: dict) -> bytes:
        return json.dumps({
            'MerchantID': merchant_id,
            'RpHeader': {'Timestamp': int(datetime.now().timestamp())},
            'TransCode': 1,
            'TransMsg': 'Success!',
            'Data': self.encrypt(plain),
        }, ensure_ascii=False).encode('utf-8')

    def trade_success(self, merchant_id: str, trade_no: str) -> dict:
        """依記錄的收款請求組成功回應（格式取自 stage 實際回應）"""
        t = self.trades.get(trade_no, {})
        now = datetime.now()
        stamp = now.strftime('%y%m%d%H%M%S')
        trade_date = t.get('trade_date') or now.strftime('%Y/%m/%d %H:%M:%S')
        return {
            'RtnCode': 1,
            'RtnMsg': 'Success!',
            'PlatformID': '',
            'MerchantID': merchant_id,
            'OrderInfo': {
                'MerchantTradeNo': trade_no,
                'TradeNo': t.setdefault('trade_no', stamp + f'{random.randint(0, 9999):04d}'),
                'TradeAmt': t.get('amount', 0),
                'TradeDate': trade_date,
                'PaymentType': 'POS',
                'ChargeFee': 0.0,
                'ProcessFee': 0.0,
                'TradeStatus': '1',
                'PaymentDate': trade_date,
            },
            'POSInfo': {
                'TerminalID': t.get('terminal_id', ''),
                'PayFrom': 'TWQR_OPAY',
                'PaymentCode': t.get('payment_code', ''),
                'StoreID': t.get('store_id', ''),
                'StoreName': '',
                'StoreAddr': '',
                'GatewayTradeNo': t.setdefault('gateway_no', stamp + f'{random.randint(0, 9999):04d}'),
            },
            'CustomField': '',
        }


# ═══════════════════════════════════════════════════════════════════════════════
#  HTTPS 通道（cloudflared quick tunnel）
#  綠界 EDC/SCP 只接受正式憑證的 https，自簽不行 → 用 trycloudflare 網址轉到本機 port
# ═══════════════════════════════════════════════════════════════════════════════

CLOUDFLARED_EXE = Path(os.environ.get('CLOUDFLARED_PATH', r'D:\tool\cloudflared\cloudflared.exe'))
CLOUDFLARED_URL = 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe'
TUNNEL_URL_RE = re.compile(rb'https://[a-z0-9-]+\.trycloudflare\.com')


# ngrok：免費帳號有一個固定網址（xxx.ngrok-free.dev），設備設定一次就好 → 優先用；開不起來才退回 cloudflared
#  需事先 `ngrok config add-authtoken <token>`；NGROK_PATH 可指定執行檔，NGROK_URL 可指定網址（付費/自訂網域）
NGROK_URL_RE = re.compile(r'https://[A-Za-z0-9.-]+')


def _find_ngrok():
    import shutil
    p = os.environ.get('NGROK_PATH') or shutil.which('ngrok')
    return p if p and os.path.exists(p) else None


def _ensure_cloudflared() -> Path:
    if CLOUDFLARED_EXE.is_file():
        return CLOUDFLARED_EXE
    import urllib.request
    CLOUDFLARED_EXE.parent.mkdir(parents=True, exist_ok=True)
    print(f"[TUNNEL] 下載 cloudflared → {CLOUDFLARED_EXE}")
    tmp = CLOUDFLARED_EXE.with_suffix('.download')
    urllib.request.urlretrieve(CLOUDFLARED_URL, tmp)
    tmp.replace(CLOUDFLARED_EXE)
    return CLOUDFLARED_EXE


_kill_job = None


def _bind_child_to_this_process(pid: int):
    """Windows：把子程序放進 Job Object（KILL_ON_JOB_CLOSE），模擬後台視窗一關，通道也跟著關"""
    global _kill_job
    if os.name != 'nt':
        return
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.OpenProcess.restype = wintypes.HANDLE
        if _kill_job is None:
            class BASIC(ctypes.Structure):
                _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64), ('PerJobUserTimeLimit', ctypes.c_int64),
                            ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                            ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                            ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD),
                            ('SchedulingClass', wintypes.DWORD)]

            class IO(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in ('r', 'w', 'o', 'rt', 'wt', 'ot')]

            class EXT(ctypes.Structure):
                _fields_ = [('Basic', BASIC), ('Io', IO), ('ProcessMemoryLimit', ctypes.c_size_t),
                            ('JobMemoryLimit', ctypes.c_size_t), ('PeakProcessMemoryUsed', ctypes.c_size_t),
                            ('PeakJobMemoryUsed', ctypes.c_size_t)]
            job = k32.CreateJobObjectW(None, None)
            info = EXT()
            info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
            _kill_job = job
        h = k32.OpenProcess(0x0001 | 0x0100, False, pid)  # PROCESS_TERMINATE | PROCESS_SET_QUOTA
        if h:
            k32.AssignProcessToJobObject(_kill_job, h)
            k32.CloseHandle(h)
    except Exception as e:
        print(f"[TUNNEL] 無法綁定子程序（模擬後台關閉時請手動關 cloudflared）: {e}")


# ═══════════════════════════════════════════════════════════════════════════════
#  綠界 EDC HTTPS 電文（POST api/v1/iso8583/encrypt）
#  EDC 反編譯（RetrofitDatFormatterImpl / AesUtils）確認的格式：
#    {"header":{"version","alg":"AES-256-GCM","requestId","timestamp"},
#     "payload":{"KI":金鑰索引,"GN":nonce,"Data":密文,"TG":tag}}   ← 全部 Base64
#    明文 = (2 bytes 長度 + ISO) 的 hex 字串；回應同格式，EDC 解密後丟掉前 2 bytes
#  金鑰：certs/ecpay_edc_aes_keys.json  {"<KI>": "<Base64 32 bytes>"}（不進 git）
# ═══════════════════════════════════════════════════════════════════════════════

ECPAY_EDC_KEY_FILE = Path(os.environ.get('ECPAY_EDC_KEY_FILE') or Path(__file__).parent / 'certs' / 'ecpay_edc_aes_keys.json')


class EcpayEdcCryptoError(Exception):
    pass


def _ecpay_edc_key(ki: str) -> bytes:
    import base64
    if not ECPAY_EDC_KEY_FILE.is_file():
        raise EcpayEdcCryptoError(
            f'缺少綠界 EDC 金鑰檔 {ECPAY_EDC_KEY_FILE}（格式：{{"KI值": "Base64 金鑰"}}）')
    try:
        keys = json.loads(ECPAY_EDC_KEY_FILE.read_text(encoding='utf-8-sig'))
    except Exception as e:
        raise EcpayEdcCryptoError(f'金鑰檔不是合法 JSON：{e}')
    b64 = keys.get(str(ki))
    if b64 is None:
        raise EcpayEdcCryptoError(f'EDC 送來的金鑰索引 KI={ki!r} 在金鑰檔裡找不到（檔案裡有：{list(keys)}）')
    try:
        key = base64.b64decode(b64)
    except Exception:
        raise EcpayEdcCryptoError(f'KI={ki} 的金鑰不是合法 Base64')
    if len(key) != 32:
        raise EcpayEdcCryptoError(f'KI={ki} 的金鑰長度是 {len(key)} bytes，AES-256 需要 32 bytes')
    return key


def ecpay_edc_decrypt(envelope: dict) -> tuple[bytes, dict]:
    """解開 EDC 送來的加密 JSON → (2 bytes 長度 + ISO, 回應用的 context)"""
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    hdr = envelope.get('header') or {}
    pl = envelope.get('payload') or {}
    ki = pl.get('KI')
    key = _ecpay_edc_key(ki)
    try:
        nonce = base64.b64decode(pl['GN'])
        ct = base64.b64decode(pl['Data']) + base64.b64decode(pl['TG'])
        plain = AESGCM(key).decrypt(nonce, ct, None).decode('utf-8')
        raw = bytes.fromhex(plain)
    except KeyError as e:
        raise EcpayEdcCryptoError(f'payload 缺欄位 {e}')
    except Exception as e:
        raise EcpayEdcCryptoError(f'解密失敗（KI={ki} 的金鑰可能不對）：{type(e).__name__}')
    return raw, {'ki': ki, 'key': key, 'requestId': hdr.get('requestId', ''),
                 'version': hdr.get('version', '1.0')}


def ecpay_edc_encrypt(raw: bytes, ctx: dict) -> bytes:
    """把 (2 bytes 長度 + ISO) 包成 EDC 看得懂的加密 JSON"""
    import base64
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    sealed = AESGCM(ctx['key']).encrypt(nonce, raw.hex().upper().encode('utf-8'), None)
    b64 = lambda b: base64.b64encode(b).decode('ascii')
    body = {
        'header': {'version': ctx.get('version') or '1.0', 'alg': 'AES-256-GCM',
                   'requestId': ctx.get('requestId', ''),
                   'timestamp': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')},
        'payload': {'KI': ctx['ki'], 'GN': b64(nonce), 'Data': b64(sealed[:-16]), 'TG': b64(sealed[-16:])},
    }
    return json.dumps(body, ensure_ascii=False).encode('utf-8')


class HostSimulator:
    def __init__(self, generator: ResponseGenerator, *,
                 tcp_port: int = 8000,
                 ws_port: int = 8001,
                 has_tpdu: bool = True,
                 mti_encoding: str = 'bcd',
                 length_header: str = '2-bytes-be',
                 response_delay: float = 0.1,
                 ssl_context: ssl.SSLContext | None = None,
                 ecpay: EcpayScpHost | None = None):
        self.generator = generator
        self.ecpay = ecpay or EcpayScpHost()
        self.tcp_port = tcp_port
        self.ws_port = ws_port
        self.has_tpdu = has_tpdu
        self.mti_encoding = mti_encoding
        self.length_header = length_header
        self.response_delay = response_delay
        self.ssl_context = ssl_context
        self.ws_clients: set = set()
        self.host_ips: list[dict] = []      # get_local_ips() 快取，WS 連入時背景更新
        self._ips_refreshing = False
        self.tx_counter = 0
        self.running = False
        self.last_tx_name: dict[str, str] = {}  # TID → 上一筆主交易名稱
        self.last_tx_bank: dict[str, str] = {}  # TID → 上一筆主交易銀行
        self.tunnel_proc: asyncio.subprocess.Process | None = None
        self.tunnel_url: str | None = None
        self.tunnel_lock = asyncio.Lock()
        self.tunnel_cancel = False

    async def ws_broadcast(self, data: dict):
        if not self.ws_clients:
            return
        msg = json.dumps(data, ensure_ascii=False)
        dead = set()
        for client in self.ws_clients:
            try:
                await client.send(msg)
            except Exception:
                dead.add(client)
        self.ws_clients -= dead

    async def refresh_host_ips(self):
        if self._ips_refreshing:
            return
        self._ips_refreshing = True
        try:
            ips = await asyncio.to_thread(get_local_ips)
        finally:
            self._ips_refreshing = False
        if ips != self.host_ips:
            self.host_ips = ips
            await self.ws_broadcast({'type': 'host_ips', 'host_ip': pick_host_ip(ips), 'host_ips': ips})

    TUNNEL_MAX_TRIES = 5
    TUNNEL_RETRY_WAIT = 30  # 秒；Cloudflare 429 限流時的重試間隔

    class _TunnelRateLimited(Exception):
        pass

    async def _open_tunnel_once(self, exe) -> str:
        """啟動一次 cloudflared，成功回傳網址；429 丟 _TunnelRateLimited，其他失敗丟 RuntimeError"""
        proc = await asyncio.create_subprocess_exec(
            str(exe), 'tunnel', '--no-autoupdate', '--url', f'http://127.0.0.1:{self.tcp_port}',
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _bind_child_to_this_process(proc.pid)
        self.tunnel_proc = proc
        url = None
        last_err = ''
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 45
        try:
            while url is None and loop.time() < deadline:
                line = await asyncio.wait_for(proc.stderr.readline(),
                                              timeout=max(1, deadline - loop.time()))
                if not line:
                    break
                m = TUNNEL_URL_RE.search(line)
                if m:
                    url = m.group(0).decode() + '/'
                elif b' ERR ' in line or b'failed' in line:
                    last_err = line.decode('utf-8', errors='replace').strip()
        except asyncio.TimeoutError:
            last_err = last_err or 'cloudflared 啟動逾時'
        if url:
            return url
        await self._kill_tunnel()
        if '429' in last_err:
            raise self._TunnelRateLimited(last_err)
        raise RuntimeError(f"cloudflared 沒有回傳網址：{last_err[-160:] or '網路被擋或 Cloudflare 忙碌'}")

    async def _open_ngrok(self, exe) -> str:
        """啟動 ngrok（固定網址），成功回傳網址，失敗丟 RuntimeError"""
        args = [exe, 'http', str(self.tcp_port), '--log', 'stderr', '--log-format', 'json']
        if os.environ.get('NGROK_URL'):
            args += ['--url', os.environ['NGROK_URL']]
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _bind_child_to_this_process(proc.pid)
        self.tunnel_proc = proc
        url = None
        last_err = ''
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30
        try:
            while url is None and loop.time() < deadline:
                line = await asyncio.wait_for(proc.stderr.readline(),
                                              timeout=max(1, deadline - loop.time()))
                if not line:
                    break
                try:
                    ev = json.loads(line)
                except Exception:
                    last_err = line.decode('utf-8', errors='replace').strip() or last_err
                    continue
                if ev.get('msg') == 'started tunnel' and ev.get('url'):
                    url = ev['url'].rstrip('/') + '/'
                elif ev.get('lvl') in ('eror', 'crit') or ev.get('err') not in (None, '<nil>'):
                    last_err = str(ev.get('err') or ev.get('msg'))
        except asyncio.TimeoutError:
            last_err = last_err or 'ngrok 啟動逾時'
        if url:
            return url
        await self._kill_tunnel()
        if 'ERR_NGROK_108' in last_err or 'ERR_NGROK_334' in last_err:
            last_err = '這個 ngrok 帳號已經有通道開在別處（免費帳號同時只能一個），請先關掉另一個'
        elif 'ERR_NGROK_4018' in last_err or 'authtoken' in last_err.lower():
            last_err = 'ngrok 還沒設定 authtoken（ngrok config add-authtoken <token>）'
        raise RuntimeError(f'ngrok 開不起來：{last_err[-200:] or "沒有回傳網址"}')

    async def start_tunnel(self) -> None:
        """開 HTTPS 通道 → http://127.0.0.1:<tcp_port>：優先 ngrok（固定網址），失敗退回 cloudflared quick tunnel → http://127.0.0.1:<tcp_port>，網址推給網頁；429 限流自動重試"""
        async with self.tunnel_lock:
            if self.tunnel_proc and self.tunnel_proc.returncode is None and self.tunnel_url:
                await self.ws_broadcast({'type': 'tunnel', 'status': 'ready', 'url': self.tunnel_url})
                return
            if self.ssl_context:
                await self.ws_broadcast({'type': 'tunnel', 'status': 'error',
                                         'message': '模擬後台目前是 --ssl 模式，通道需要一般模式（不帶 --ssl）重開'})
                return
            self.tunnel_cancel = False
            await self.ws_broadcast({'type': 'tunnel', 'status': 'starting'})
            try:
                url = None
                ngrok = _find_ngrok()
                if ngrok:
                    try:
                        url = await self._open_ngrok(ngrok)
                        print(f"[TUNNEL] ngrok 固定網址: {url}")
                    except RuntimeError as e:
                        print(f"[TUNNEL] {e} → 改用 Cloudflare 臨時網址")
                        await self.ws_broadcast({'type': 'tunnel', 'status': 'starting',
                                                 'message': f'{e}，改用 Cloudflare 臨時網址…'})
                exe = None if url else await asyncio.to_thread(_ensure_cloudflared)
                for attempt in range(1, (0 if url else self.TUNNEL_MAX_TRIES) + 1):
                    try:
                        url = await self._open_tunnel_once(exe)
                        break
                    except self._TunnelRateLimited:
                        if attempt == self.TUNNEL_MAX_TRIES:
                            raise RuntimeError(f'Cloudflare 限流（429），已重試 {attempt} 次都失敗，'
                                               '請過 10~15 分鐘再按')
                        for remain in range(self.TUNNEL_RETRY_WAIT, 0, -5):
                            if self.tunnel_cancel:
                                raise RuntimeError('已取消')
                            msg = (f'Cloudflare 限流（429），{remain} 秒後自動重試'
                                   f'（第 {attempt + 1}/{self.TUNNEL_MAX_TRIES} 次）')
                            await self.ws_broadcast({'type': 'tunnel', 'status': 'starting', 'message': msg})
                            await asyncio.sleep(5)
                        print(f"[TUNNEL] 429 限流，第 {attempt + 1}/{self.TUNNEL_MAX_TRIES} 次重試")
                        await self.ws_broadcast({'type': 'tunnel', 'status': 'starting',
                                                 'message': f'重試中（第 {attempt + 1}/{self.TUNNEL_MAX_TRIES} 次）…'})
                if self.tunnel_cancel:
                    await self._kill_tunnel()
                    raise RuntimeError('已取消')
                self.tunnel_url = url
                asyncio.create_task(self._watch_tunnel(self.tunnel_proc))
                print(f"[TUNNEL] HTTPS 通道已開啟: {url} → 127.0.0.1:{self.tcp_port}")
                await self.ws_broadcast({'type': 'tunnel', 'status': 'ready', 'url': url})
            except Exception as e:
                await self._kill_tunnel()
                msg = str(e)
                print(f"[TUNNEL] 失敗: {msg}")
                if msg == '已取消':
                    await self.ws_broadcast({'type': 'tunnel', 'status': 'stopped'})
                else:
                    await self.ws_broadcast({'type': 'tunnel', 'status': 'error', 'message': msg})

    async def _watch_tunnel(self, proc):
        """持續讀掉 cloudflared 的輸出（不讀 pipe 會塞住），結束時通知網頁"""
        while await proc.stderr.readline():
            pass
        await proc.wait()
        if self.tunnel_proc is proc:
            self.tunnel_proc = None
            self.tunnel_url = None
            print("[TUNNEL] 通道已關閉")
            await self.ws_broadcast({'type': 'tunnel', 'status': 'stopped'})

    async def _kill_tunnel(self):
        proc = self.tunnel_proc
        self.tunnel_proc = None
        self.tunnel_url = None
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()

    async def stop_tunnel(self):
        self.tunnel_cancel = True  # 重試等待中也能取消（start_tunnel 每 5 秒檢查）
        async with self.tunnel_lock:
            await self._kill_tunnel()
        print("[TUNNEL] 已手動關閉通道")
        await self.ws_broadcast({'type': 'tunnel', 'status': 'stopped'})

    async def adb_type_text(self, text: str) -> None:
        """用 adb shell input text 把文字打進設備目前focus 的輸入框（例：通道網址），結果推給網頁"""
        async def run(*args, timeout=15):
            p = await asyncio.create_subprocess_exec(
                'adb', *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(p.communicate(), timeout=timeout)
            return p.returncode, out.decode('utf-8', errors='replace').strip()

        try:
            if not text or not re.fullmatch(r'[A-Za-z0-9:/._-]+', text):
                raise RuntimeError(f'只支援網址字元，收到：{text!r}')
            try:
                _, out = await run('devices')
            except FileNotFoundError:
                raise RuntimeError('找不到 adb，請確認 Android platform-tools 有在 PATH')
            devices = [ln.split('\t')[0] for ln in out.splitlines()[1:] if ln.endswith('\tdevice')]
            if not devices:
                raise RuntimeError('沒有偵測到設備：請確認 USB 已接上、adb 已授權（adb devices 要看到 device）')
            if len(devices) > 1:
                raise RuntimeError(f'接了 {len(devices)} 台設備（{", ".join(devices)}），請只留要設定的那台')
            code, out = await run('-s', devices[0], 'shell', 'input', 'text', text)
            if code != 0 or 'Exception' in out or 'Error' in out:
                raise RuntimeError(f'adb input 失敗：{out[-160:] or code}')
            print(f"[ADB] 已輸入到設備 {devices[0]}：{text}")
            await self.ws_broadcast({'type': 'adb_type', 'ok': True,
                                     'message': f'已輸入到設備 {devices[0]}，請在設備上確認並儲存'})
        except Exception as e:
            msg = 'adb 逾時（設備沒回應）' if isinstance(e, asyncio.TimeoutError) else str(e)
            print(f"[ADB] 失敗: {msg}")
            await self.ws_broadcast({'type': 'adb_type', 'ok': False, 'message': msg})

    async def handle_ws_client(self, ws, path=None):
        self.ws_clients.add(ws)
        print(f"[WS] 監控客戶端連入 ({len(self.ws_clients)} 個)")
        await ws.send(json.dumps({
            'type': 'sim_status',
            'status': 'running',
            'tcp_port': self.tcp_port,
            'has_tpdu': self.has_tpdu,
            'mti_encoding': self.mti_encoding,
            'default_rc': self.generator.default_rc,
            'host_ip': pick_host_ip(self.host_ips),
            'host_ips': self.host_ips,
            'delay': self.response_delay,
            'timeout_mode': self.generator.timeout_mode,
            'field_overrides': self.generator.field_overrides,
            'active_bank': self.generator.active_bank,
            'available_banks': list(self.generator.response_profiles.keys()),
            'tunnel_url': self.tunnel_url,
        }, ensure_ascii=False))
        asyncio.create_task(self.refresh_host_ips())   # 網卡可能剛插拔，背景重抓
        try:
            async for raw in ws:
                try:
                    data = json.loads(raw)
                    cmd = data.get('command', '')
                    if cmd == 'set_response_code':
                        self.generator.default_rc = data.get('code', '00')
                        await self.ws_broadcast({
                            'type': 'config_updated',
                            'default_rc': self.generator.default_rc
                        })
                        print(f"[SIM] 預設回應碼改為: {self.generator.default_rc}")
                    elif cmd == 'set_override':
                        key = data.get('key', '')
                        code = data.get('code', '')
                        if code:
                            self.generator.overrides[key] = code
                        elif key in self.generator.overrides:
                            del self.generator.overrides[key]
                        await self.ws_broadcast({
                            'type': 'config_updated',
                            'overrides': self.generator.overrides
                        })
                    elif cmd == 'set_delay':
                        self.response_delay = max(0.0, float(data.get('delay', 0.1)))
                        await self.ws_broadcast({
                            'type': 'config_updated',
                            'delay': self.response_delay
                        })
                        print(f"[SIM] 回應延遲改為: {self.response_delay}s")
                    elif cmd == 'set_timeout':
                        mode = data.get('mode', 'none')
                        self.generator.timeout_mode = mode
                        self.generator.timeout_count = int(data.get('count', 1))
                        self.generator.tx_since_timeout = 0
                        await self.ws_broadcast({
                            'type': 'config_updated',
                            'timeout_mode': mode,
                            'timeout_count': self.generator.timeout_count,
                        })
                        print(f"[SIM] Timeout 模式: {mode}")
                    elif cmd == 'set_field_overrides':
                        self.generator.field_overrides = data.get('fields', {})
                        await self.ws_broadcast({
                            'type': 'config_updated',
                            'field_overrides': self.generator.field_overrides,
                        })
                        fo = self.generator.field_overrides
                        print(f"[SIM] 欄位覆蓋: {fo if fo else '(清除)'}")
                    elif cmd == 'set_active_bank':
                        bank = data.get('bank', None)
                        if bank == '' or bank == 'auto':
                            self.generator.active_bank = None
                            print("[SIM] 切換為自動匹配模式")
                        else:
                            self.generator.active_bank = bank
                            print(f"[SIM] 指定銀行規格: {bank}")
                        await self.ws_broadcast({
                            'type': 'config_updated',
                            'active_bank': self.generator.active_bank,
                        })
                    elif cmd == 'start_tunnel':
                        asyncio.create_task(self.start_tunnel())
                    elif cmd == 'stop_tunnel':
                        asyncio.create_task(self.stop_tunnel())
                    elif cmd == 'adb_type_text':
                        asyncio.create_task(self.adb_type_text(str(data.get('text', ''))))
                    elif cmd == 'ping':
                        await ws.send(json.dumps({'type': 'pong'}))
                except json.JSONDecodeError:
                    pass
        except Exception:
            pass
        finally:
            self.ws_clients.discard(ws)
            print(f"[WS] 監控客戶端離線 ({len(self.ws_clients)} 個)")

    async def read_message(self, reader: asyncio.StreamReader) -> bytes | None:
        """讀取一筆完整 ISO 8583 訊息（含 length header）"""
        try:
            if self.length_header == '2-bytes-be':
                hdr = await asyncio.wait_for(reader.readexactly(2), timeout=60)
                msg_len = struct.unpack('>H', hdr)[0]
            elif self.length_header == '2-bytes-le':
                hdr = await asyncio.wait_for(reader.readexactly(2), timeout=60)
                msg_len = struct.unpack('<H', hdr)[0]
            elif self.length_header == '4-bytes-ascii':
                hdr = await asyncio.wait_for(reader.readexactly(4), timeout=60)
                msg_len = int(hdr.decode('ascii'))
            else:
                hdr = await asyncio.wait_for(reader.readexactly(2), timeout=60)
                msg_len = struct.unpack('>H', hdr)[0]

            if msg_len <= 0 or msg_len > 9999:
                print(f"  [WARN] 異常長度: {msg_len}")
                return None

            body = await asyncio.wait_for(reader.readexactly(msg_len), timeout=10)
            return body

        except asyncio.TimeoutError:
            return None
        except asyncio.IncompleteReadError:
            return None
        except Exception as e:
            print(f"  [ERROR] 讀取失敗: {e}")
            return None

    def build_length_header(self, body: bytes) -> bytes:
        msg_len = len(body)
        if self.length_header == '2-bytes-be':
            return struct.pack('>H', msg_len)
        elif self.length_header == '2-bytes-le':
            return struct.pack('<H', msg_len)
        elif self.length_header == '4-bytes-ascii':
            return str(msg_len).zfill(4).encode('ascii')
        return struct.pack('>H', msg_len)

    async def _read_http_request(self, reader: asyncio.StreamReader):
        """讀取 HTTP 請求，回傳 (method, path, headers_dict, body_bytes)"""
        header_data = b''
        while b'\r\n\r\n' not in header_data:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=30)
            if not chunk:
                return None
            header_data += chunk

        header_end = header_data.index(b'\r\n\r\n')
        header_text = header_data[:header_end].decode('latin-1')
        remaining = header_data[header_end + 4:]

        lines = header_text.split('\r\n')
        request_line = lines[0]
        parts = request_line.split(' ', 2)
        method = parts[0] if len(parts) >= 1 else ''
        path = parts[1] if len(parts) >= 2 else '/'

        headers = {}
        for line in lines[1:]:
            if ':' in line:
                k, v = line.split(':', 1)
                headers[k.strip().lower()] = v.strip()

        content_length = int(headers.get('content-length', '0'))
        body = remaining
        while len(body) < content_length:
            chunk = await asyncio.wait_for(reader.read(4096), timeout=10)
            if not chunk:
                break
            body += chunk

        return method, path, headers, body[:content_length]

    async def _read_tcp_message_with_peek(self, reader, peek: bytes):
        """peek 已讀了前 4 bytes，接著讀完 length header 和 body"""
        try:
            if self.length_header == '2-bytes-be':
                hdr = peek[:2]
                msg_len = struct.unpack('>H', hdr)[0]
                extra = peek[2:]
            elif self.length_header == '2-bytes-le':
                hdr = peek[:2]
                msg_len = struct.unpack('<H', hdr)[0]
                extra = peek[2:]
            elif self.length_header == '4-bytes-ascii':
                hdr = peek
                msg_len = int(hdr.decode('ascii'))
                extra = b''
            else:
                hdr = peek[:2]
                msg_len = struct.unpack('>H', hdr)[0]
                extra = peek[2:]

            if msg_len <= 0 or msg_len > 9999:
                return None

            need = msg_len - len(extra)
            if need > 0:
                rest = await asyncio.wait_for(reader.readexactly(need), timeout=10)
                return extra + rest
            return extra[:msg_len]
        except Exception:
            return None

    async def _process_tcp_message(self, body: bytes, writer):
        """處理一筆 raw TCP ISO 8583 訊息（原有邏輯）"""
        self.tx_counter += 1
        tx_id = self.tx_counter
        ts = datetime.now().strftime('%H:%M:%S.%f')[:-3]

        try:
            req = Iso8583Message.parse(body, has_tpdu=self.has_tpdu,
                                       mti_encoding=self.mti_encoding)
        except Exception as e:
            print(f"  [#{tx_id}] 解析失敗: {e}")
            print(f"  [#{tx_id}] RAW: {body.hex()}")
            await self.ws_broadcast({
                'type': 'error',
                'tx_id': tx_id,
                'message': f'解析失敗: {e}',
                'raw_hex': body.hex(),
            })
            return

        bank, tx_name, rule = self.generator.match_rule(req.mti, req.fields)
        tid = req.fields.get(41, '')

        if req.mti == '0220' and req.fields.get(3) == '250000' and tid:
            last = self.last_tx_name.get(tid)
            if last and tx_name and '一般銷售' in tx_name:
                suffix = tx_name.split('_', 1)[1] if '_' in tx_name else ''
                base = last.split('_', 1)[0]
                tx_name = f"{base}_{suffix}" if suffix else base

        if req.mti == '0202' and tid:
            last = self.last_tx_name.get(tid)
            if last:
                if not tx_name:
                    tx_name = f"{last}_Confirm"
                elif 'Confirm' not in tx_name:
                    tx_name = f"{tx_name}_Confirm"
                if not bank:
                    bank = self.last_tx_bank.get(tid)

        if req.mti in ('0100', '0200') and tid and tx_name:
            self.last_tx_name[tid] = tx_name
            if bank:
                self.last_tx_bank[tid] = bank

        if tx_name and 22 in req.fields:
            f22 = req.fields[22]
            entry = f22[1:3] if len(f22) >= 3 else f22[:2]
            suffixes = {
                '01': '手輸', '02': '刷卡', '05': '晶片',
                '07': '感應', '77': '感應', '71': '感應',
                '80': 'FALLBACK', '90': 'FALLBACK',
                '91': '感應', '92': 'FALLBACK',
            }
            suffix = suffixes.get(entry)
            if suffix:
                has_suffix = any(s in tx_name for s in
                                 ('刷卡', '晶片', '感應', '手輸',
                                  'FALLBACK', '4DBC'))
                if not has_suffix:
                    tx_name = f"{tx_name}_{suffix}"

        if tx_name:
            if 54 in req.fields and req.fields[54].strip():
                tx_name = '小費'
            # GP/台新 F63 Table 10 才是分期；結帳（0500）的 F63 是對帳資料（例：彰銀 tag 101 台灣Pay 筆數），不能套用
            elif '分期' not in tx_name and 63 in req.fields and req.mti != '0500':
                f63 = req.fields[63]
                idx = f63.find('10')
                if idx >= 0 and idx + 12 <= len(f63) and f63[idx+2:idx+12].isdigit():
                    tx_name = f"分期{tx_name}"

        print(f"  [#{tx_id}] {ts} ← REQ {req.summary()}")
        if bank:
            print(f"  [#{tx_id}]   匹配: {bank} / {tx_name}")
        else:
            print(f"  [#{tx_id}]   未匹配規格，使用通用回應")

        await self.ws_broadcast({
            'type': 'request',
            'tx_id': tx_id,
            'timestamp': ts,
            'mti': req.mti,
            'bank': bank,
            'tx_name': tx_name,
            'fields': {str(k): v for k, v in req.fields.items()},
            'raw_hex': body.hex(),
        })

        if self.generator.should_timeout():
            print(f"  [#{tx_id}] {ts} !! TIMEOUT (不回應)")
            await self.ws_broadcast({
                'type': 'response',
                'tx_id': tx_id,
                'timestamp': datetime.now().strftime('%H:%M:%S.%f')[:-3],
                'mti': '',
                'fields': {},
                'response_code': 'TIMEOUT',
                'raw_hex': '',
            })
            return

        if self.response_delay > 0:
            await asyncio.sleep(self.response_delay)

        resp = self.generator.generate_response(req)
        resp_body = resp.build(has_tpdu=self.has_tpdu,
                               mti_encoding=self.mti_encoding)

        response_data = self.build_length_header(resp_body) + resp_body
        writer.write(response_data)
        await writer.drain()

        print(f"  [#{tx_id}] {ts} → RSP {resp.summary()}")

        await self.ws_broadcast({
            'type': 'response',
            'tx_id': tx_id,
            'timestamp': datetime.now().strftime('%H:%M:%S.%f')[:-3],
            'mti': resp.mti,
            'fields': {str(k): v for k, v in resp.fields.items()},
            'response_code': resp.fields.get(39, '??'),
            'raw_hex': resp_body.hex(),
            'checks': resp.checks,
        })

    def _build_http_response(self, status: int, body: bytes,
                              content_type: str = 'application/octet-stream') -> bytes:
        status_text = {200: 'OK', 400: 'Bad Request', 404: 'Not Found'}.get(status, 'OK')
        header = (
            f'HTTP/1.1 {status} {status_text}\r\n'
            f'Content-Type: {content_type}\r\n'
            f'Content-Length: {len(body)}\r\n'
            f'Connection: close\r\n'
            f'\r\n'
        )
        return header.encode('latin-1') + body

    async def _handle_ecpay(self, path: str, body: bytes, reader, writer):
        """綠界 SCP 主機 API：GenPaymentCode / Refund / QueryTrade"""
        api = path.rstrip('/').rsplit('/', 1)[-1]
        ec = self.ecpay
        self.tx_counter += 1
        tx_id = self.tx_counter
        ts = datetime.now().strftime('%H:%M:%S.%f')[:-3]

        try:
            outer = json.loads(body.decode('utf-8'))
            plain = ec.decrypt(outer['Data'])
        except Exception as e:
            print(f"  [#{tx_id}] [ECPAY] {api} 解析/解密失敗: {e}")
            print(f"  [#{tx_id}] RAW: {body[:500]!r}")
            await self.ws_broadcast({'type': 'error', 'tx_id': tx_id,
                                     'message': f'綠界 {api} 解密失敗: {e}',
                                     'raw_hex': body.hex()})
            writer.write(self._build_http_response(400, b'Bad Request'))
            await writer.drain()
            return

        merchant_id = str(outer.get('MerchantID') or ec.find_key(plain, 'MerchantID') or '')
        trade_no = str(ec.find_key(plain, 'MerchantTradeNo') or '')
        print(f"  [#{tx_id}] {ts} ← [ECPAY] {api}  MerchantTradeNo={trade_no}")
        print(f"  [#{tx_id}]   明文: {json.dumps(plain, ensure_ascii=False)}")

        tx_name = {'GenPaymentCode': '掃碼收款', 'Refund': '退貨',
                   'QueryTrade': 'Timeout 發查'}.get(api, api)
        if api == 'QueryTrade':
            orig = ec.trades.get(trade_no)
            if orig and orig.get('hang_at'):
                gap = (datetime.now() - orig['hang_at']).total_seconds()
                tx_name += f'（原交易掛住後 {gap:.1f}s）'
                print(f"  [#{tx_id}]   ★ 收到發查！距原交易掛住 {gap:.1f}s")
            else:
                print(f"  [#{tx_id}]   ★ 收到發查（查無模擬器記錄的原交易）")

        await self.ws_broadcast({
            'type': 'request', 'tx_id': tx_id, 'timestamp': ts,
            'mti': api, 'bank': '綠界SCP', 'tx_name': tx_name,
            'fields': ec.flatten(plain), 'raw_hex': body.hex(),
        })

        async def respond(resp_plain: dict):
            data = ec.build_response(merchant_id, resp_plain)
            writer.write(self._build_http_response(200, data, 'application/json; charset=utf-8'))
            await writer.drain()
            rc = str(resp_plain.get('RtnCode', ''))
            print(f"  [#{tx_id}] → [ECPAY] {api} RtnCode={rc} {resp_plain.get('RtnMsg', '')}")
            await self.ws_broadcast({
                'type': 'response', 'tx_id': tx_id,
                'timestamp': datetime.now().strftime('%H:%M:%S.%f')[:-3],
                'mti': api, 'fields': ec.flatten(resp_plain),
                'response_code': '00' if rc == '1' else rc,
                'raw_hex': data.hex(),
            })

        if api in ('GenPaymentCode', 'Refund'):
            if api == 'GenPaymentCode' and trade_no:
                ec.trades[trade_no] = {
                    'amount': ec.find_key(plain, 'TotalAmount') or 0,
                    'trade_date': ec.find_key(plain, 'MerchantTradeDate'),
                    'payment_code': ec.find_key(plain, 'PaymentCode') or '',
                    'terminal_id': ec.find_key(plain, 'TerminalID') or '',
                    'store_id': ec.find_key(plain, 'StoreID') or '',
                }
            if ec.trade_mode == 'hang':
                if trade_no:
                    ec.trades.setdefault(trade_no, {})['hang_at'] = datetime.now()
                print(f"  [#{tx_id}] !! {api} 掛住不回應，等 SCP 逾時…")
                await self.ws_broadcast({
                    'type': 'response', 'tx_id': tx_id,
                    'timestamp': datetime.now().strftime('%H:%M:%S.%f')[:-3],
                    'mti': '', 'fields': {}, 'response_code': 'TIMEOUT', 'raw_hex': '',
                })
                start = datetime.now()
                try:
                    while await asyncio.wait_for(reader.read(4096), timeout=600):
                        pass
                except (asyncio.TimeoutError, ConnectionError):
                    pass
                gap = (datetime.now() - start).total_seconds()
                print(f"  [#{tx_id}]   SCP 在 {gap:.1f}s 後斷線（= SCP 端逾時秒數）")
                return
            if api == 'GenPaymentCode':
                await respond(ec.trade_success(merchant_id, trade_no))
            else:
                await respond({'RtnCode': 1, 'RtnMsg': '成功', 'MerchantID': merchant_id,
                               'OrderInfo': {'MerchantTradeNo': trade_no}})
            return

        if api == 'QueryTrade':
            if ec.query_mode == 'success' and trade_no in ec.trades:
                await respond(ec.trade_success(merchant_id, trade_no))
            else:
                await respond({'RtnCode': 10000185, 'RtnMsg': 'Cant not find the trade data'})
            return

        print(f"  [#{tx_id}]   未支援的綠界 API: {api}，回 404")
        writer.write(self._build_http_response(404, b'Not Found'))
        await writer.drain()

    async def handle_connection(self, reader: asyncio.StreamReader,
                                writer: asyncio.StreamWriter):
        addr = writer.get_extra_info('peername')
        proto = 'HTTPS' if self.ssl_context else 'TCP'
        print(f"\n[{proto}] POS 連入: {addr}")
        await self.ws_broadcast({
            'type': 'connection',
            'action': 'connected',
            'address': str(addr),
        })

        try:
            # 偵測是 HTTP 還是 raw TCP（先 peek 開頭幾 bytes）
            peek = await asyncio.wait_for(reader.read(4), timeout=60)
            if not peek:
                return
            is_http = peek[:3] in (b'GET', b'POS', b'PUT') or peek[:4] in (b'POST', b'HEAD')

            if is_http:
                # HTTP 模式：從 POST body 取出 ISO 電文
                # 把 peek 放回去重新讀完整 HTTP
                full_data = peek + await asyncio.wait_for(reader.read(65536), timeout=30)
                header_end = full_data.find(b'\r\n\r\n')
                if header_end < 0:
                    writer.write(self._build_http_response(400, b'Bad Request'))
                    await writer.drain()
                    return

                header_text = full_data[:header_end].decode('latin-1')
                remaining = full_data[header_end + 4:]

                headers = {}
                for line in header_text.split('\r\n')[1:]:
                    if ':' in line:
                        k, v = line.split(':', 1)
                        headers[k.strip().lower()] = v.strip()

                content_length = int(headers.get('content-length', '0'))
                http_body = remaining
                while len(http_body) < content_length:
                    chunk = await asyncio.wait_for(reader.read(4096), timeout=10)
                    if not chunk:
                        break
                    http_body += chunk
                http_body = http_body[:content_length]

                req_path = header_text.split('\r\n', 1)[0].split(' ')[1] \
                    if ' ' in header_text.split('\r\n', 1)[0] else '/'
                print(f"  [HTTP] POST {req_path} {len(http_body)} bytes")

                if '/Cashier/' in req_path:
                    await self._handle_ecpay(req_path, http_body, reader, writer)
                    return

                req_method = header_text.split(' ', 1)[0].upper()
                if req_method in ('HEAD', 'GET'):
                    # EDC 的連線測試（Retrofit @HEAD("."）
                    writer.write(self._build_http_response(200, b''))
                    await writer.drain()
                    return

                # 綠界 EDC：body 是 AES-256-GCM 加密 JSON → 解開成 (長度 + ISO)
                ecpay_ctx = None
                if http_body[:1] == b'{':
                    try:
                        envelope = json.loads(http_body.decode('utf-8'))
                    except Exception:
                        envelope = None
                    if isinstance(envelope, dict) and \
                            str((envelope.get('header') or {}).get('alg', '')).upper() == 'AES-256-GCM':
                        try:
                            http_body, ecpay_ctx = ecpay_edc_decrypt(envelope)
                            print(f"  [ECPAY-EDC] 已解密（KI={ecpay_ctx['ki']}），ISO {len(http_body)} bytes")
                        except EcpayEdcCryptoError as e:
                            print(f"  [ECPAY-EDC] {e}")
                            self.tx_counter += 1
                            await self.ws_broadcast({'type': 'error', 'tx_id': self.tx_counter,
                                                     'message': f'綠界 EDC 電文無法解密：{e}'})
                            writer.write(self._build_http_response(
                                400, json.dumps({'error': str(e)}, ensure_ascii=False).encode('utf-8'),
                                'application/json; charset=utf-8'))
                            await writer.drain()
                            return

                if len(http_body) < 4:
                    writer.write(self._build_http_response(400, b'Empty body'))
                    await writer.drain()
                    return

                # HTTP body 裡面就是 length header + ISO 8583
                body = http_body
                # 嘗試解開 length header
                if self.length_header == '2-bytes-be' and len(body) >= 2:
                    msg_len = struct.unpack('>H', body[:2])[0]
                    if msg_len == len(body) - 2:
                        body = body[2:]
                elif self.length_header == '2-bytes-le' and len(body) >= 2:
                    msg_len = struct.unpack('<H', body[:2])[0]
                    if msg_len == len(body) - 2:
                        body = body[2:]

                self.tx_counter += 1
                tx_id = self.tx_counter
                ts = datetime.now().strftime('%H:%M:%S.%f')[:-3]

                try:
                    req = Iso8583Message.parse(body, has_tpdu=self.has_tpdu,
                                               mti_encoding=self.mti_encoding)
                except Exception as e:
                    print(f"  [#{tx_id}] 解析失敗: {e}")
                    print(f"  [#{tx_id}] RAW: {body.hex()}")
                    writer.write(self._build_http_response(400, b'Parse error'))
                    await writer.drain()
                    return

                bank, tx_name, rule = self.generator.match_rule(req.mti, req.fields)
                tid = req.fields.get(41, '')

                if req.mti == '0220' and req.fields.get(3) == '250000' and tid:
                    last = self.last_tx_name.get(tid)
                    if last and tx_name and '一般銷售' in tx_name:
                        suffix = tx_name.split('_', 1)[1] if '_' in tx_name else ''
                        base = last.split('_', 1)[0]
                        tx_name = f"{base}_{suffix}" if suffix else base

                if req.mti == '0202' and tid:
                    last = self.last_tx_name.get(tid)
                    if last:
                        if not tx_name:
                            tx_name = f"{last}_Confirm"
                        elif 'Confirm' not in tx_name:
                            tx_name = f"{tx_name}_Confirm"
                        if not bank:
                            bank = self.last_tx_bank.get(tid)

                if req.mti in ('0100', '0200') and tid and tx_name:
                    self.last_tx_name[tid] = tx_name
                    if bank:
                        self.last_tx_bank[tid] = bank

                if tx_name and 22 in req.fields:
                    f22 = req.fields[22]
                    entry = f22[1:3] if len(f22) >= 3 else f22[:2]
                    suffixes = {
                        '01': '手輸', '02': '刷卡', '05': '晶片',
                        '07': '感應', '77': '感應', '71': '感應',
                        '80': 'FALLBACK', '90': 'FALLBACK',
                        '91': '感應', '92': 'FALLBACK',
                    }
                    suffix = suffixes.get(entry)
                    if suffix:
                        has_suffix = any(s in tx_name for s in
                                         ('刷卡', '晶片', '感應', '手輸',
                                          'FALLBACK', '4DBC'))
                        if not has_suffix:
                            tx_name = f"{tx_name}_{suffix}"

                print(f"  [#{tx_id}] {ts} ← REQ {req.summary()}")
                if bank:
                    print(f"  [#{tx_id}]   匹配: {bank} / {tx_name}")

                await self.ws_broadcast({
                    'type': 'request',
                    'tx_id': tx_id,
                    'timestamp': ts,
                    'mti': req.mti,
                    'bank': bank,
                    'tx_name': tx_name,
                    'fields': {str(k): v for k, v in req.fields.items()},
                    'raw_hex': body.hex(),
                })

                if self.generator.should_timeout():
                    print(f"  [#{tx_id}] {ts} !! TIMEOUT (不回應)")
                    await self.ws_broadcast({
                        'type': 'response',
                        'tx_id': tx_id,
                        'timestamp': datetime.now().strftime('%H:%M:%S.%f')[:-3],
                        'mti': '',
                        'fields': {},
                        'response_code': 'TIMEOUT',
                        'raw_hex': '',
                    })
                    return

                if self.response_delay > 0:
                    await asyncio.sleep(self.response_delay)

                resp = self.generator.generate_response(req)
                resp_body = resp.build(has_tpdu=self.has_tpdu,
                                       mti_encoding=self.mti_encoding)

                # HTTP 回應：length header + ISO body（綠界 EDC 要再加密包成 JSON）
                response_data = self.build_length_header(resp_body) + resp_body
                if ecpay_ctx:
                    writer.write(self._build_http_response(
                        200, ecpay_edc_encrypt(response_data, ecpay_ctx), 'application/json; charset=utf-8'))
                else:
                    writer.write(self._build_http_response(200, response_data))
                await writer.drain()

                print(f"  [#{tx_id}] {ts} → RSP {resp.summary()}")

                await self.ws_broadcast({
                    'type': 'response',
                    'tx_id': tx_id,
                    'timestamp': datetime.now().strftime('%H:%M:%S.%f')[:-3],
                    'mti': resp.mti,
                    'fields': {str(k): v for k, v in resp.fields.items()},
                    'response_code': resp.fields.get(39, '??'),
                    'raw_hex': resp_body.hex(),
                    'checks': resp.checks,
                })
                return  # HTTP 是 request-response，處理完就關連線

            # ── raw TCP 模式（原有邏輯）──────────────────────────────────
            # 把 peek 放回 reader 的 buffer
            # asyncio.StreamReader 沒有 unread，用一個小 wrapper 處理
            # 直接把 peek 當作第一筆 message 的開頭
            first_body = await self._read_tcp_message_with_peek(reader, peek)
            if first_body is not None:
                await self._process_tcp_message(first_body, writer)

            while True:
                body = await self.read_message(reader)
                if body is None:
                    break
                await self._process_tcp_message(body, writer)

        except ConnectionResetError:
            print(f"[{proto}] 連線被 POS 重置: {addr}")
        except Exception as e:
            print(f"[{proto}] 連線異常: {addr} — {e}")
            traceback.print_exc()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            print(f"[{proto}] POS 斷線: {addr}")
            await self.ws_broadcast({
                'type': 'connection',
                'action': 'disconnected',
                'address': str(addr),
            })

    async def start(self):
        self.running = True

        # 啟動 TCP Server（支援 SSL）
        tcp_server = await asyncio.start_server(
            self.handle_connection, '0.0.0.0', self.tcp_port,
            ssl=self.ssl_context)

        # 啟動 WebSocket Server（若有安裝 websockets）
        ws_server = None
        if websockets:
            ws_server = await websockets.serve(
                self.handle_ws_client, '127.0.0.1', self.ws_port,
                origins=ALLOWED_ORIGINS,
                ping_interval=25, ping_timeout=10)

        proto = 'HTTPS(SSL)' if self.ssl_context else 'TCP'
        print("=" * 58)
        print("  POS Host Simulator — 模擬銀行後台")
        print(f"  {proto} 監聽: 0.0.0.0:{self.tcp_port}")
        self.host_ips = await asyncio.to_thread(get_local_ips)
        for i, it in enumerate(self.host_ips):
            mark = '★' if i == 0 else ' '
            print(f"  {mark} POS 連線: {it['ip']}:{self.tcp_port}  [{it['label']}] {it['alias']}")
        if ws_server:
            print(f"  WS   監控: ws://127.0.0.1:{self.ws_port}")
        else:
            print("  WS   監控: (未安裝 websockets，略過)")
        print(f"  TPDU     : {'有' if self.has_tpdu else '無'}")
        print(f"  MTI 編碼 : {self.mti_encoding.upper()}")
        print(f"  Length    : {self.length_header}")
        print(f"  預設回應碼: {self.generator.default_rc}")
        print(f"  回應延遲 : {self.response_delay}s")
        print(f"  規格數   : {sum(len(v) for v in self.generator.rules.values())} 種交易")
        print("=" * 58)
        print("等待 POS 連線中…（按 Ctrl+C 停止）\n")

        await asyncio.Future()


# ═══════════════════════════════════════════════════════════════════════════════
#  SSL 自簽憑證
# ═══════════════════════════════════════════════════════════════════════════════

def _ensure_self_signed_cert(cert_dir: Path):
    """產生自簽憑證供 HTTPS 使用，已存在則跳過"""
    cert_file = cert_dir / 'server.crt'
    key_file = cert_dir / 'server.key'
    if cert_file.exists() and key_file.exists():
        return str(cert_file), str(key_file)

    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        import datetime as _dt

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, 'POS Host Simulator'),
        ])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(_dt.datetime.now(_dt.timezone.utc))
            .not_valid_after(_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=3650))
            .add_extension(
                x509.SubjectAlternativeName([
                    x509.DNSName('localhost'),
                    x509.IPAddress(ipaddress.IPv4Address('127.0.0.1')),
                    x509.IPAddress(ipaddress.IPv4Address('0.0.0.0')),
                ]),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )

        cert_dir.mkdir(parents=True, exist_ok=True)
        key_file.write_bytes(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ))
        cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        print(f"[SSL] 已產生自簽憑證: {cert_file}")
        return str(cert_file), str(key_file)

    except ImportError:
        import subprocess
        cert_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run([
            'openssl', 'req', '-x509', '-newkey', 'rsa:2048',
            '-keyout', str(key_file), '-out', str(cert_file),
            '-days', '3650', '-nodes',
            '-subj', '/CN=POS Host Simulator',
        ], check=True, capture_output=True)
        print(f"[SSL] 已透過 openssl 產生自簽憑證: {cert_file}")
        return str(cert_file), str(key_file)


def _create_ssl_context(cert_file: str, key_file: str):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_file, key_file)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


# ═══════════════════════════════════════════════════════════════════════════════
#  自我測試
# ═══════════════════════════════════════════════════════════════════════════════

def self_test():
    """建構一筆模擬 0200 交易並測試解析 + 回應流程"""
    print("\n[自我測試] 開始\n")

    # 建構 request
    req = Iso8583Message()
    req.tpdu = bytes.fromhex('6000000000')
    req.mti = '0200'
    req.fields = {
        2:  '4761340000000019',
        3:  '000000',
        4:  '000000001000',
        11: '000001',
        14: '2512',
        22: '0512',
        24: '001',
        25: '00',
        35: '4761340000000019D2512101',
        41: 'TERM0001',
        42: 'MERCHANT0000001',
        62: '000001',
    }

    # 組包
    body = req.build(has_tpdu=True, mti_encoding='bcd')
    print(f"  Request 組包: {len(body)} bytes")
    print(f"  HEX: {body.hex()}")

    # 解析
    parsed = Iso8583Message.parse(body, has_tpdu=True, mti_encoding='bcd')
    print(f"\n  解析結果: MTI={parsed.mti}")
    for fid in sorted(parsed.fields.keys()):
        print(f"    Field {fid:3d}: {parsed.fields[fid]}")

    # 生成回應
    gen = ResponseGenerator({}, '00')
    resp = gen.generate_response(parsed)
    resp_body = resp.build(has_tpdu=True, mti_encoding='bcd')
    print(f"\n  Response 組包: {len(resp_body)} bytes")
    print(f"  HEX: {resp_body.hex()}")

    # 驗証回應
    resp_parsed = Iso8583Message.parse(resp_body, has_tpdu=True, mti_encoding='bcd')
    print(f"\n  回應解析: MTI={resp_parsed.mti}")
    for fid in sorted(resp_parsed.fields.keys()):
        print(f"    Field {fid:3d}: {resp_parsed.fields[fid]}")

    # 檢查
    assert parsed.mti == '0200', f"MTI 解析錯誤: {parsed.mti}"
    assert parsed.fields[3] == '000000', f"F3 解析錯誤: {parsed.fields[3]}"
    assert resp_parsed.mti == '0210', f"RSP MTI 錯誤: {resp_parsed.mti}"
    assert resp_parsed.fields[39] == '00', f"RSP F39 錯誤: {resp_parsed.fields[39]}"

    print("\n[自我測試] PASS - 全部通過！\n")


# ═══════════════════════════════════════════════════════════════════════════════
#  主程式
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    ap = argparse.ArgumentParser(description='POS Host Simulator')
    ap.add_argument('--port', type=int, default=8000,
                    help='TCP 監聽埠號 (預設 8000)')
    ap.add_argument('--ws-port', type=int, default=8001,
                    help='WebSocket 監控埠號 (預設 8001)')
    ap.add_argument('--response-code', default='00',
                    help='預設回應碼 (預設 00=核准)')
    ap.add_argument('--no-tpdu', action='store_true',
                    help='電文不含 TPDU header')
    ap.add_argument('--mti-ascii', action='store_true',
                    help='MTI 用 ASCII 編碼（預設 BCD）')
    ap.add_argument('--length-header', default='2-bytes-be',
                    choices=['2-bytes-be', '2-bytes-le', '4-bytes-ascii'],
                    help='長度 header 格式 (預設 2-bytes-be)')
    ap.add_argument('--delay', type=float, default=0.1,
                    help='回應延遲秒數 (預設 0.1)')
    ap.add_argument('--bank', default=None,
                    help='指定使用哪家銀行規格回應 (預設自動匹配)')
    ap.add_argument('--ssl', action='store_true',
                    help='啟用 HTTPS（自動產生自簽憑證）')
    ap.add_argument('--ecpay-trade', default='hang', choices=['hang', 'success'],
                    help='綠界 SCP 收款/退貨：hang=掛住不回應（測 timeout 發查）, success=回成功')
    ap.add_argument('--ecpay-query', default='success', choices=['success', 'not_found'],
                    help='綠界 SCP 發查(QueryTrade)：success=回原交易成功, not_found=查無交易')
    ap.add_argument('--ecpay-hash-key', default=ECPAY_STAGE_HASH_KEY)
    ap.add_argument('--ecpay-hash-iv', default=ECPAY_STAGE_HASH_IV)
    ap.add_argument('--self-test', action='store_true',
                    help='執行自我測試')
    args = ap.parse_args()

    if args.self_test:
        self_test()
        return

    # 載入規格
    rules_dir = os.path.join(os.path.dirname(__file__), 'rules')
    rules = load_rules(rules_dir)
    response_profiles = load_response_profiles(rules_dir)

    if rules:
        banks = list(rules.keys())
        total = sum(len(v) for v in rules.values())
        print(f"[INFO] 已載入 {len(banks)} 家銀行、{total} 種交易規格")
        for b in banks:
            print(f"  → {b}: {len(rules[b])} 種")
    else:
        print("[WARN] 未載入任何規格，將使用通用回應")

    if response_profiles:
        print(f"[INFO] 已載入 {len(response_profiles)} 份回應 profile: "
              f"{', '.join(response_profiles.keys())}")
    else:
        print("[INFO] 未載入回應 profile，使用通用回應邏輯")

    gen = ResponseGenerator(rules, args.response_code, response_profiles)
    if args.bank:
        gen.active_bank = args.bank
        print(f"[INFO] 指定銀行: {args.bank}")

    ssl_ctx = None
    if args.ssl:
        cert_dir = Path(__file__).parent / 'certs'
        cert_file, key_file = _ensure_self_signed_cert(cert_dir)
        ssl_ctx = _create_ssl_context(cert_file, key_file)
        print(f"[SSL] 已啟用 HTTPS 模式")

    sim = HostSimulator(
        gen,
        tcp_port=args.port,
        ws_port=args.ws_port,
        has_tpdu=not args.no_tpdu,
        mti_encoding='ascii' if args.mti_ascii else 'bcd',
        length_header=args.length_header,
        response_delay=args.delay,
        ssl_context=ssl_ctx,
        ecpay=EcpayScpHost(args.ecpay_hash_key, args.ecpay_hash_iv,
                           args.ecpay_trade, args.ecpay_query),
    )
    print(f"[ECPAY] 綠界 SCP 主機：收款/退貨={args.ecpay_trade}，發查={args.ecpay_query}")

    try:
        asyncio.run(sim.start())
    except KeyboardInterrupt:
        print("\n[INFO] Simulator 已停止")


if __name__ == '__main__':
    main()
