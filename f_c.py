#!/usr/bin/env python3
"""f_c.py - 固件多格式统一转换器（替代此前 8 个独立单向转换脚本）

支持格式（任意互转，按文件扩展名识别）:
  .dat  文本，每行 2 个十六进制字符 = 1 字节
  .bin  纯二进制
  .rom  文本，每行 2/4/8 个十六进制字符 = 1/2/4 字节（行长全文件必须统一，否则报错）
        多字节行按 --endian 解释，默认小端: 行 "0123" -> 字节 23 01
  .hex  标准 Intel HEX（记录类型 00/01/02/03/04/05，校验和错误告警不中断）
        --base/--end 截取第一段窗口；--base2/--end2 再截取第二段窗口，内容追加在第一段之后
        --len1 指定第一段总长度（不足用 --fill 补齐；不指定则不填充直接拼接）
  .h    C 头文件，uint8_t 数组，每行 16 字节，行尾 /* offset */ 注释

用法:
  python f_c.py <input> <output> [选项]
  python f_c.py <input> --all [--outdir DIR]
"""

import argparse
import os
import re
import sys

FORMATS = ('dat', 'bin', 'rom', 'hex', 'h')

HEX_DIGITS = set('0123456789abcdefABCDEF')


def die(msg):
    print('错误: ' + msg, file=sys.stderr)
    sys.exit(1)


def warn(msg):
    print('警告: ' + msg, file=sys.stderr)


def hex_int(s):
    try:
        return int(s, 16)
    except ValueError:
        raise argparse.ArgumentTypeError('无效的十六进制数: %r' % s)


def hex_byte(s):
    v = hex_int(s)
    if not 0 <= v <= 0xff:
        raise argparse.ArgumentTypeError('字节值应在 00~ff 之间: %r' % s)
    return v


def is_hex(s):
    return all(c in HEX_DIGITS for c in s)


def text_lines(path, fmt):
    """读入文本格式文件，返回去掉了行尾符的行列表。"""
    try:
        with open(path, 'r', encoding='ascii') as f:
            return f.read().splitlines()
    except UnicodeDecodeError:
        die('%s 不是合法的 %s 文件（包含非 ASCII 字符）: %s' % (path, fmt, fmt))
    except OSError as e:
        die('无法读取 %s: %s' % (path, e))


# ---------------------------------------------------------------- readers
# 统一数据模型: (base_addr, bytearray)

def read_bin(path, args):
    try:
        with open(path, 'rb') as f:
            return 0, bytearray(f.read())
    except OSError as e:
        die('无法读取 %s: %s' % (path, e))


def read_dat(path, args):
    data = bytearray()
    remain = args.skip
    for lineno, raw in enumerate(text_lines(path, 'dat'), 1):
        s = raw.strip()
        if not s:
            continue
        if remain > 0:
            remain -= 1
            continue
        if len(s) != 2 or not is_hex(s):
            die('dat 第 %d 行非法（应为 2 个十六进制字符 = 1 字节）: %r' % (lineno, s))
        data.append(int(s, 16))
    if not data:
        die('dat 文件中没有数据: %s' % path)
    return 0, data


def read_rom(path, args):
    data = bytearray()
    width_chars = None
    remain = args.skip
    for lineno, raw in enumerate(text_lines(path, 'rom'), 1):
        s = raw.strip()
        if not s:
            continue
        if remain > 0:
            remain -= 1
            continue
        if not is_hex(s):
            die('rom 第 %d 行包含非十六进制字符: %r' % (lineno, s))
        if width_chars is None:
            if len(s) not in (2, 4, 8):
                die('rom 第 %d 行行长非法（应为 2/4/8 个十六进制字符）: %r' % (lineno, s))
            width_chars = len(s)
        if len(s) != width_chars:
            die('rom 第 %d 行行长不一致（首行确定每行 %d 个字符，此行 %d 个）: %r'
                % (lineno, width_chars, len(s), s))
        data += int(s, 16).to_bytes(width_chars // 2, args.endian)
    if not data:
        die('rom 文件中没有数据: %s' % path)
    return 0, data


def hex_segment(path, cells, lo_b, hi_b, fill, what):
    """取 cells 中 [lo_b, hi_b] 窗口内的字节，窗口内间隙用 fill 补齐。

    lo_b/hi_b 为 None 表示该侧不限制。返回 (段起始地址, 数据)。"""
    sub = {a: b for a, b in cells.items()
           if (lo_b is None or a >= lo_b) and (hi_b is None or a <= hi_b)}
    if not sub:
        die('hex 文件在%s [%s, %s] 内没有数据: %s'
            % (what,
               '0x%x' % lo_b if lo_b is not None else 'MIN',
               '0x%x' % hi_b if hi_b is not None else 'MAX', path))
    lo, hi = min(sub), max(sub)
    start = lo_b if (lo_b is not None and lo_b < lo) else lo
    data = bytearray([fill]) * (hi - start + 1)
    for a, b in sub.items():
        data[a - start] = b
    return start, data


def read_hex(path, args):
    cells = {}          # 绝对地址 -> 字节
    addr_hi = 0         # 扩展地址（type 02/04 累积）
    seen_data = False
    try:
        f = open(path, 'r', encoding='ascii')
    except (OSError, UnicodeDecodeError) as e:
        die('无法读取 %s: %s' % (path, e))
    with f:
        for lineno, raw in enumerate(f, 1):
            s = raw.strip()
            if not s:
                continue
            if not s.startswith(':'):
                die('hex 第 %d 行缺少起始冒号: %r' % (lineno, s))
            try:
                rec = bytes.fromhex(s[1:])
            except ValueError:
                die('hex 第 %d 行包含非十六进制字符' % lineno)
            if len(rec) < 5:
                die('hex 第 %d 行记录太短' % lineno)
            count, rtype, csum = rec[0], rec[3], rec[-1]
            payload = rec[4:-1]
            if len(payload) != count:
                die('hex 第 %d 行长度字段 %d 与实际载荷 %d 字节不符'
                    % (lineno, count, len(payload)))
            calc = sum(rec) & 0xff        # 整条记录（含校验位）求和应为 0
            if calc:
                warn('hex 第 %d 行校验和错误（整记录求和为 %02X，应为 00），继续处理'
                     % (lineno, calc))
            addr = (rec[1] << 8) | rec[2]
            if rtype == 0x00:                       # 数据（全量收集，窗口过滤在后）
                seen_data = True
                for i, b in enumerate(payload):
                    cells[addr_hi + addr + i] = b
            elif rtype == 0x01:                     # 文件结束
                break
            elif rtype == 0x02:                     # 扩展段地址
                if count >= 2:
                    addr_hi = ((payload[0] << 8) | payload[1]) << 4
            elif rtype == 0x04:                     # 扩展线性地址
                if count >= 2:
                    addr_hi = ((payload[0] << 8) | payload[1]) << 16
            elif rtype in (0x03, 0x05):             # 起始地址，忽略
                pass
            else:
                warn('hex 第 %d 行: 未知记录类型 %02X，已忽略' % (lineno, rtype))
    if not seen_data:
        die('hex 文件中没有数据记录: %s' % path)
    if not cells:
        die('hex 文件中没有数据: %s' % path)
    if args.base2 is not None:                      # 双窗口：第二段拼接在第一段后
        if args.base is None or args.end is None:
            die('使用 --base2/--end2 追加第二段时，必须同时用 --base/--end 指定第一段窗口')
        s1, d1 = hex_segment(path, cells, args.base, args.end, args.fill, '第一段窗口')
        _, d2 = hex_segment(path, cells, args.base2, args.end2, args.fill, '第二段窗口')
        if args.len1 is not None:                   # 第一段填充到固定总长
            if len(d1) > args.len1:
                die('第一段数据 %d 字节，超过 --len1 指定的 %d（0x%x）字节'
                    % (len(d1), args.len1, args.len1))
            d1 = d1 + bytearray([args.fill]) * (args.len1 - len(d1))
        if args.base2 <= args.end and args.base <= args.end2:
            warn('第二段窗口与第一段重叠，重叠字节会在输出中重复出现')
        return s1, d1 + d2
    return hex_segment(path, cells, args.base, args.end, args.fill, '地址窗口')


def read_h(path, args):
    try:
        with open(path, 'r', encoding='latin-1') as f:
            text = f.read()
    except OSError as e:
        die('无法读取 %s: %s' % (path, e))
    text = re.sub(r'/\*.*?\*/', ' ', text, flags=re.S)   # 去 /* */ 注释
    text = re.sub(r'//[^\n]*', ' ', text)                # 去 // 注释
    m = re.search(r'\{(.*?)\}', text, flags=re.S)        # 首个数组初始化块
    if not m:
        die('h 文件中未找到数组初始化 {...} 块: %s' % path)
    body = m.group(1)
    toks = re.findall(r'0[xX][0-9a-fA-F]{1,2}', body)
    if not toks:
        die('h 文件数组中未找到 0x.. 字节: %s' % path)
    leftover = re.sub(r'0[xX][0-9a-fA-F]{1,2}|[\s,]+', '', body)
    if leftover:
        warn('h 文件数组中存在无法识别的内容（已忽略）: %r' % leftover[:40])
    return 0, bytearray(int(t, 16) for t in toks)


# ---------------------------------------------------------------- writers

def write_bin(path, blob, args):
    try:
        with open(path, 'wb') as f:
            f.write(blob[1])
    except OSError as e:
        die('无法写入 %s: %s' % (path, e))


def write_dat(path, blob, args):
    try:
        with open(path, 'w', encoding='ascii') as f:
            f.writelines('%02x\n' % b for b in blob[1])
    except OSError as e:
        die('无法写入 %s: %s' % (path, e))


def write_rom(path, blob, args):
    base, data = blob
    w = args.rom_width
    d = data + bytearray([args.pad]) * (-len(data) % w)
    try:
        with open(path, 'w', encoding='ascii') as f:
            for i in range(0, len(d), w):
                f.write('%0*x\n' % (w * 2, int.from_bytes(d[i:i + w], args.endian)))
    except OSError as e:
        die('无法写入 %s: %s' % (path, e))


def make_hex_record(addr, rtype, payload=b''):
    head = bytes([len(payload), (addr >> 8) & 0xff, addr & 0xff, rtype])
    csum = (-sum(head + payload)) & 0xff
    return ':%s%s%02X' % (head.hex().upper(), payload.hex().upper(), csum)


def write_hex(path, blob, args):
    base, data = blob
    lines = []
    cur_hi = 0
    i = 0
    while i < len(data):
        a = base + i
        hi = a >> 16
        if hi != cur_hi:                       # 需要扩展线性地址记录
            lines.append(make_hex_record(0, 0x04, hi.to_bytes(2, 'big')))
            cur_hi = hi
        room = min(16, 0x10000 - (a & 0xffff))  # 记录不跨 64K 边界
        chunk = bytes(data[i:i + room])
        lines.append(make_hex_record(a & 0xffff, 0x00, chunk))
        i += len(chunk)
    lines.append(':00000001FF')
    try:
        with open(path, 'w', encoding='ascii') as f:
            f.write('\n'.join(lines) + '\n')
    except OSError as e:
        die('无法写入 %s: %s' % (path, e))


def sanitize_ident(name):
    s = re.sub(r'[^A-Za-z0-9_]', '_', name)
    if not s or s[0].isdigit():
        s = '_' + s
    return s


def write_h(path, blob, args):
    base, data = blob
    name = sanitize_ident(args.name if args.name
                          else os.path.splitext(os.path.basename(path))[0])
    attr = ' __attribute__((aligned(%d)))' % args.align if args.align else ''
    try:
        with open(path, 'w', encoding='ascii') as f:
            f.write('// auto-generated by f_c.py\n')
            f.write('// len = %d bytes\n' % len(data))
            f.write('#include <stdint.h>\n\n')
            f.write('%suint8_t%s %s[] = {\n'
                    % ('const ' if args.const else '', attr, name))
            for i in range(0, len(data), 16):
                row = ''.join('0x%02x,' % b for b in data[i:i + 16])
                f.write('%s /* 0x%08x */\n' % (row, i))
            f.write('};\n')
    except OSError as e:
        die('无法写入 %s: %s' % (path, e))


READERS = {'dat': read_dat, 'bin': read_bin, 'rom': read_rom,
           'hex': read_hex, 'h': read_h}
WRITERS = {'dat': write_dat, 'bin': write_bin, 'rom': write_rom,
           'hex': write_hex, 'h': write_h}


# ---------------------------------------------------------------- main

def detect_fmt(path, what):
    ext = os.path.splitext(path)[1].lower().lstrip('.')
    if ext not in FORMATS:
        die('%s %r 无法识别格式（支持 %s）'
            % (what, path, '/'.join('.' + f for f in FORMATS)))
    return ext


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog='f_c.py',
        description='dat / bin / rom / hex / h 多格式互转工具',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n'
               '  f_c.py Flash.bin out.dat\n'
               '  f_c.py flash.rom out.bin --skip 128\n'
               '  f_c.py YC3121_Keil.hex out.bin --base 1000000 --end 1ffffff\n'
               '  f_c.py yc3122_Keil.hex out.rom --base 1000000 --end 1ffffff --endian big\n'
               '  f_c.py app.hex out.bin --base 1000000 --end 1ffffff --base2 3000000 --end2 3000fff --len1 40000\n'
               '  f_c.py Flash.bin out.rom --head 512      # 复刻旧 f_bin2rom 的 512 字节零头\n'
               '  f_c.py Flash.bin --all                    # 一次生成其余 4 种格式\n')
    p.add_argument('input', help='输入文件（按扩展名识别: .dat/.bin/.rom/.hex/.h）')
    p.add_argument('output', nargs='?', help='输出文件（按扩展名识别）')
    p.add_argument('--all', dest='all_fmts', action='store_true',
                   help='生成除输入格式外的全部 4 种格式（用输入主干名命名）')
    p.add_argument('--outdir', help='配合 --all 的输出目录（默认与输入同目录）')
    p.add_argument('--endian', choices=['little', 'big'], default='little',
                   help='rom 一行 2/4 字节时的大小端，默认 little（行 "0123" -> 字节 23 01）')
    p.add_argument('--rom-width', type=int, choices=[1, 2, 4], default=4,
                   help='rom 写出时每行字节数，默认 4')
    p.add_argument('--base', type=hex_int, default=None,
                   help='hex 读取窗口起点（十六进制，含）；输入非 hex 且输出为 hex 时兼作写出基地址')
    p.add_argument('--end', type=hex_int, default=None,
                   help='hex 读取窗口终点（十六进制，含），如 1ffffff')
    p.add_argument('--base2', type=hex_int, default=None,
                   help='hex 读取第二段窗口起点（十六进制），该段内容追加在第一段之后')
    p.add_argument('--end2', type=hex_int, default=None,
                   help='hex 读取第二段窗口终点（十六进制，含），与 --base2 成对使用')
    p.add_argument('--len1', type=hex_int, default=None, metavar='N',
                   help='hex 双窗口时第一段总长度（十六进制字节数），不足用 --fill 补齐；'
                        '不指定则不填充，第二段紧跟第一段实际结尾')
    p.add_argument('--fill', type=hex_byte, default=0x00,
                   help='hex 读时间隙填充字节，默认 00')
    p.add_argument('--skip', type=int, default=0, metavar='N',
                   help='dat/rom 读取时跳过前 N 个数据行')
    p.add_argument('--head', type=int, default=0, metavar='N',
                   help='数据头部补 N 个 0x00 字节（如 512 复刻旧 f_bin2rom 行为）')
    p.add_argument('--pad', type=hex_byte, default=0x00,
                   help='rom 写出时尾部补齐字节，默认 00')
    p.add_argument('--name', help='h 数组名（默认取输出文件名主干）')
    p.add_argument('--const', dest='const', action='store_true', default=True,
                   help='h 数组带 const（默认）')
    p.add_argument('--no-const', dest='const', action='store_false',
                   help='h 数组不带 const')
    p.add_argument('--align', type=int, metavar='N',
                   help='h 数组加 __attribute__((aligned(N)))')
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    in_fmt = detect_fmt(args.input, '输入文件')
    if not os.path.isfile(args.input):
        die('输入文件不存在: %s' % args.input)

    if args.all_fmts:
        if args.output:
            die('使用 --all 时不要再指定输出文件')
        outdir = args.outdir or os.path.dirname(os.path.abspath(args.input))
        os.makedirs(outdir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(args.input))[0]
        targets = [(os.path.join(outdir, stem + '.' + f), f)
                   for f in FORMATS if f != in_fmt]
    else:
        if not args.output:
            die('缺少输出文件参数（或改用 --all 一次生成全部格式）')
        targets = [(args.output, detect_fmt(args.output, '输出文件'))]

    if args.skip and in_fmt not in ('dat', 'rom'):
        warn('--skip 仅对 dat/rom 输入有效，已忽略')
    if (args.end is not None or args.base2 is not None or args.fill != 0) \
            and in_fmt != 'hex':
        warn('--end/--base2/--end2/--fill 仅对 hex 输入有效，已忽略')
    if args.len1 is not None and args.base2 is None:
        warn('--len1 仅在双窗口（--base2/--end2）时有效，已忽略')
    if args.base is not None and in_fmt != 'hex' \
            and 'hex' not in (f for _, f in targets):
        warn('--base 仅对 hex 读写有效，已忽略')
    if (args.base2 is None) != (args.end2 is None):
        die('--base2 与 --end2 必须成对使用')
    if args.base2 is not None and in_fmt == 'hex' \
            and any(f == 'hex' for _, f in targets):
        warn('双窗口拼接后输出为 hex 时，第二段的地址信息会丢失（两段被当作连续数据）')

    base, data = READERS[in_fmt](args.input, args)
    if args.head > 0:
        data = bytearray(args.head) + data
    if not data:
        die('输入中没有数据')

    for path, fmt in targets:
        out_base = base
        if fmt == 'hex' and in_fmt != 'hex' and args.base is not None:
            out_base = args.base            # bin/dat/rom -> hex 时指定基地址
        WRITERS[fmt](path, (out_base, data), args)
        print('%s(%s) -> %s(%s): %d 字节, base=0x%x'
              % (args.input, in_fmt, path, fmt, len(data), out_base))


if __name__ == '__main__':
    # 管道/重定向下按 UTF-8 输出，避免中文乱码（真实控制台走 WriteConsoleW 不受影响）
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    main()
